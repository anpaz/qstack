from collections import Counter
from dataclasses import replace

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
    lower_cliffords_to_h2,
    lower_encodings,
    lower_factories,
    lower_t_injection,
)
from qstack.passes import encodings, factories
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import VerificationError, installed_rule_backends
from qstack.verification.verifier import _check_step
from tests.support import FOUR_T, steane_step, verdict_of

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


def _names(module):
    return Counter(op.name for op in module.walk())


def test_each_factory_becomes_its_preparation_and_an_encode():
    before = steane_step(CallbackRegistry())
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
    before = lower_factories(steane_step(CallbackRegistry()))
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


def test_the_atoms_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_atoms(lower_t_injection(compile_qasm(FOUR_T), registry))
    assert _check_step(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "atoms.sx", "atoms.rz"]
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(20)} == {(1,)}


def test_the_h2_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_h2(lower_t_injection(compile_qasm(FOUR_T), registry))
    assert _check_step(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "h2.u1"]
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
    source = steane_step(CallbackRegistry())
    with pytest.raises(VerificationError) as refused:
        lower_factories(source)
    step = refused.value.result
    report = _check_step(step, cache=False)
    assert report.status == "REFUTED"
    verdict = verdict_of(report, step, "unfold")
    assert (verdict.status, verdict.backend) == ("REFUTED", "structural")
    assert verdict.detail == "the target is not the definition of qec.factory"


def test_a_factory_for_another_code_is_built_for_that_code():
    _require_quivalence()
    text = module_text(steane_step(CallbackRegistry()).module)
    # Flipping the sign of logical Z swaps the code's two logical states: another code.
    assert text.count('logical_z "+ZZZZZZZ"') == 4
    other = parse_module(text.replace('logical_z "+ZZZZZZZ"', 'logical_z "-ZZZZZZZ"'))
    factory_step = lower_factories(other)
    encoder_step = lower_encodings(factory_step)
    assert not any(op.name in ("qec.factory", "qstack.encode") for op in encoder_step.module.walk())
    assert _check_step(factory_step).status == "VERIFIED"
    assert _check_step(encoder_step).status == "VERIFIED"
