from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from qstack.compilation import module_text, parse_module
from qstack.dialect.cliffords import ZOp
from qstack.dialect.core import EncodeOp
from qstack.dialect.qec import FactoryOp
from qstack.encoding import Encoding
from qstack.passes import (
    SteaneLowering,
    lower_cliffords_to_atoms,
    lower_encodings,
    lower_factories,
    lower_steane,
    lower_surface_code,
    lower_t_injection,
)
from qstack.passes import encodings, factories
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends
from qstack.verification.plugins import ExternalRuleBackend
from qstack.verification.verifier import _check_step

# H T^4 H = H Z H = X, so the program always measures 1.
_FOUR_T = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; t q[0]; t q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""

_CODES = {
    "steane": SteaneLowering.encoding,
    "rep3_bit": Rep3BitLowering.encoding,
    "rep3_phase": Rep3PhaseLowering.encoding,
    "five_qubit": Encoding(5, ("+XZZXI", "+IXZZX", "+XIXZZ", "+ZXIXZ"), "+XXXXX", "+ZZZZZ"),
    # Signs that need a z, an s, and both on the seed.
    "minus_x": Encoding(3, ("+ZZI", "+IZZ"), "-XXX", "+ZZZ"),
    "y_logical": Encoding(3, ("+ZZI", "+IZZ"), "+YYY", "+ZZZ"),
    "minus_y_logical": Encoding(3, ("+ZZI", "+IZZ"), "-YYY", "+ZZZ"),
}

_MATRICES = {
    "H": np.array([[1, 1], [1, -1]]) / np.sqrt(2),
    "S": np.diag([1, 1j]),
    "Z": np.diag([1, -1]),
    "CX": np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 1], [0, 0, 1, 0]]),
}


def _require_quivalence():
    if "quivalence" not in {backend.name for backend in installed_rule_backends()}:
        pytest.skip("install ./verifiers/quivalence")


def _encode(gates, seed: np.ndarray, width: int) -> np.ndarray:
    """Run the encoder on ``seed`` and ``|0...0>``; wire zero is the most significant bit."""
    state = np.kron(seed, np.eye(2 ** (width - 1))[0]).reshape((2,) * width)
    for gate, wires in gates:
        local = _MATRICES[gate].reshape((2,) * (2 * len(wires)))
        state = np.moveaxis(
            np.tensordot(local, state, axes=(range(len(wires), 2 * len(wires)), wires)), range(len(wires)), wires
        )
    return state.reshape(-1)


@pytest.mark.parametrize("code", _CODES)
def test_the_encoder_encodes_every_state(code):
    encoding = _CODES[code]
    gates = encodings.encoder(encoding)
    assert {gate for gate, _ in gates} <= {"H", "S", "Z", "CX"}
    rng = np.random.default_rng(7)
    for _ in range(3):
        seed = rng.normal(size=2) + 1j * rng.normal(size=2)
        seed /= np.linalg.norm(seed)
        assert abs(
            np.vdot(encoding.encode_state(seed), _encode(gates, seed, encoding.physical_qubits))
        ) == pytest.approx(1.0)


def _steane_step(registry):
    return lower_steane(lower_t_injection(compile_qasm(_FOUR_T), registry), registry)


def _names(module):
    return Counter(op.name for op in module.walk())


def test_each_factory_becomes_its_preparation_and_an_encode():
    before = _steane_step(CallbackRegistry())
    step = lower_factories(before)
    text = module_text(step.module)
    assert module_text(parse_module(text)) == text
    expected = _names(before.module)
    assert expected.pop("qec.factory") == 4
    expected.update({"magic.t_state": 4, "qstack.encode": 4})
    assert _names(step.module) == expected
    for encode in (op for op in step.module.walk() if isinstance(op, EncodeOp)):
        assert encode.encoding == SteaneLowering.encoding
        assert [operand.owner.name for operand in encode.qubits] == ["magic.t_state"]


def test_each_encode_becomes_the_encoder_and_everything_else_is_copied():
    before = lower_factories(_steane_step(CallbackRegistry()))
    step = lower_encodings(before)
    text = module_text(step.module)
    assert module_text(parse_module(text)) == text
    expected = _names(before.module)
    assert expected.pop("qstack.encode") == 4
    gates = encodings.encoder(SteaneLowering.encoding)
    for _ in range(4):
        expected.update({"qstack.alloc": 6})
        expected.update(f"cliffords.{gate.lower()}" for gate, _ in gates)
    assert _names(step.module) == expected


def _verdict(report, result, kind):
    (rule,) = (rule for rule in result.witness.rules if rule.kind == kind)
    (verdict,) = (item for item in report.rules if item.rule == rule.id)
    return verdict


def test_the_factory_encoder_and_atoms_steps_verify_and_run():
    _require_quivalence()
    registry = CallbackRegistry()
    factory_step = lower_factories(_steane_step(registry))
    encoder_step = lower_encodings(factory_step)
    atoms = lower_cliffords_to_atoms(encoder_step)
    for result, kind, backend in (
        (factory_step, "unfold", ("structural",)),
        # The first installed backend that decides the rule checks it.
        (encoder_step, "encoder", ("pauliverse", "qcec", "quivalence")),
        (atoms, "preparation", ("quivalence",)),
    ):
        report = _check_step(result)
        assert report.status == "VERIFIED"
        verdict = _verdict(report, result, kind)
        assert (verdict.status, len(verdict.sites)) == ("VERIFIED", 4)
        assert verdict.backend in backend
    # The atoms step builds each one-qubit magic state from sx and rz.
    assert not any(op.name == "magic.t_state" for op in atoms.module.walk())
    # Each magic state is built encoded, so the program still always measures 1.
    assert {tuple(Machine(num_qubits=14, registry=registry).single_shot(encoder_step)) for _ in range(3)} == {(1,)}


def test_the_atoms_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_atoms(lower_t_injection(compile_qasm(_FOUR_T), registry))
    assert _check_step(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "atoms.sx", "atoms.rz"]
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(20)} == {(1,)}


@pytest.mark.parametrize("change", ["another-code", "a-gate-before-encoding"])
def test_a_factory_unfolded_wrongly_is_refuted(change, monkeypatch):
    lower = factories.FactoryLowering._lower_factory
    flipped = replace(SteaneLowering.encoding, logical_z="-" + SteaneLowering.encoding.logical_z[1:])

    def tampered(self, source, operands, context):
        (preparation, original), _, kind = lower(self, source, operands, context)
        original.erase()
        if change == "another-code":
            encode = EncodeOp(preparation.results, flipped)
            return [preparation, encode], tuple(encode.results), kind
        z = ZOp(preparation.results[0])
        encode = EncodeOp([z.result], SteaneLowering.encoding)
        return [preparation, z, encode], tuple(encode.results), kind

    monkeypatch.setattr(factories.FactoryLowering, "_lower_factory", tampered)
    step = lower_factories(_steane_step(CallbackRegistry()))
    report = _check_step(step, cache=False)
    assert report.status == "REFUTED"
    verdict = _verdict(report, step, "unfold")
    assert (verdict.status, verdict.backend) == ("REFUTED", "structural")
    assert verdict.detail == "the target is not the definition of qec.factory"


@pytest.mark.parametrize("change", ["drop-a-gate", "wrong-seed"])
def test_a_wrong_encoder_is_refuted(change, monkeypatch):
    _require_quivalence()
    gates = encodings.encoder(SteaneLowering.encoding)
    wrong = gates[:-1] if change == "drop-a-gate" else (("S", (0,)), *gates)
    monkeypatch.setattr(encodings, "encoder", lambda encoding: wrong)
    step = lower_encodings(lower_factories(_steane_step(CallbackRegistry())))
    report = _check_step(step, cache=False)
    assert report.status == "REFUTED"
    verdict = _verdict(report, step, "encoder")
    assert verdict.status == "REFUTED" and verdict.backend in ("pauliverse", "qcec", "quivalence")
    assert "does not encode every state" in verdict.detail


def test_a_factory_for_another_code_is_built_for_that_code():
    _require_quivalence()
    text = module_text(_steane_step(CallbackRegistry()).module)
    # Flipping the sign of logical Z swaps the code's two logical states: another code.
    assert text.count('logical_z "+ZZZZZZZ"') == 4
    other = parse_module(text.replace('logical_z "+ZZZZZZZ"', 'logical_z "-ZZZZZZZ"'))
    factory_step = lower_factories(other)
    encoder_step = lower_encodings(factory_step)
    assert not any(op.name in ("qec.factory", "qstack.encode") for op in encoder_step.module.walk())
    assert _check_step(factory_step).status == "VERIFIED"
    assert _check_step(encoder_step).status == "VERIFIED"


def test_encoder_width_is_decided_by_each_plugin(tmp_path):
    quivalence = pytest.importorskip("quivalence")
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_qasm(_FOUR_T), registry)
    step = lower_encodings(lower_factories(lower_surface_code(injected, registry, distance=3)))
    artifact = tmp_path / "surface-encoder.json"
    step.save(artifact)
    (rule,) = (r for r in step.witness.rules if r.kind == "encoder")

    def plugin(name, limit):
        def check(payload):
            # The rule names a code and no state, so every factory in the code shares it.
            assert payload["source"] == {
                "name": "qstack.encode",
                "inputs": 1,
                "encoding": payload["source"]["encoding"],
            }
            assert payload["source"]["encoding"]["physical_qubits"] == 13
            return dict(quivalence.MatrixVerifier(max_state_qubits=limit).check(payload), backend=name)

        check.supported_rule_kinds = ("encoder",)
        return ExternalRuleBackend(SimpleNamespace(name=name, load=lambda: check))

    report = _check_step(artifact, backends=(plugin("small", 10), plugin("large", 13)), cache=False)
    result = next(item for item in report.rules if item.rule == rule.id)
    assert [(a.backend, a.status) for a in result.attempts] == [
        ("small", "UNSUPPORTED"),
        ("large", "VERIFIED"),
    ]
    assert result.status == "VERIFIED"
    assert "exceeds state limit 10" in result.attempts[0].detail
