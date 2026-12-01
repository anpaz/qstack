from collections import Counter

import numpy as np
import pytest

from qstack.compilation import module_text, parse_module
from qstack.encoding import Encoding
from qstack.passes import (
    SteaneLowering,
    lower_cliffords_to_atoms,
    lower_factories,
    lower_steane,
    lower_t_injection,
)
from qstack.passes import factories
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends, verify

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
    gates = factories.encoder(encoding)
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


def test_each_factory_is_built_and_everything_else_is_copied():
    before = _steane_step(CallbackRegistry())
    step = lower_factories(before)
    text = module_text(step.module)
    assert module_text(parse_module(text)) == text

    def names(module):
        return Counter(op.name for op in module.walk())

    expected = names(before.module)
    assert expected.pop("qec.factory") == 4
    gates = factories.encoder(SteaneLowering.encoding)
    for _ in range(4):
        expected.update({"magic.t_state": 1, "qstack.alloc": 6})
        expected.update(f"cliffords.{gate.lower()}" for gate, _ in gates)
    assert names(step.module) == expected


def test_the_factory_step_and_the_atoms_step_verify_and_run():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_factories(_steane_step(registry))
    atoms = lower_cliffords_to_atoms(step)
    for result in (step, atoms):
        report = verify(result)
        assert report.status == "VERIFIED"
        (rule,) = (rule for rule in result.witness.rules if rule.kind == "preparation")
        (verdict,) = (item for item in report.rules if item.rule == rule.id)
        assert (verdict.status, verdict.backend, len(verdict.sites)) == ("VERIFIED", "quivalence", 4)
    # The atoms step builds each one-qubit magic state from sx and rz.
    assert not any(op.name == "magic.t_state" for op in atoms.module.walk())
    # Each magic state is built encoded, so the program still always measures 1.
    assert {tuple(Machine(num_qubits=14, registry=registry).single_shot(step)) for _ in range(3)} == {(1,)}


def test_the_atoms_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_atoms(lower_t_injection(compile_qasm(_FOUR_T), registry))
    assert verify(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "atoms.sx", "atoms.rz"]
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(20)} == {(1,)}


@pytest.mark.parametrize("change", ["drop-a-gate", "wrong-seed"])
def test_a_wrong_encoder_is_refuted(change, monkeypatch):
    _require_quivalence()
    gates = factories.encoder(SteaneLowering.encoding)
    wrong = gates[:-1] if change == "drop-a-gate" else (("S", (0,)), *gates)
    monkeypatch.setattr(factories, "encoder", lambda encoding: wrong)
    step = lower_factories(_steane_step(CallbackRegistry()))
    report = verify(step)
    assert report.status == "REFUTED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    (verdict,) = (item for item in report.rules if item.rule == rule.id)
    assert (verdict.status, verdict.backend) == ("REFUTED", "quivalence")
    assert "does not prepare the source's state" in verdict.detail


def test_a_factory_for_another_code_is_built_for_that_code():
    _require_quivalence()
    text = module_text(_steane_step(CallbackRegistry()).module)
    # Flipping the sign of logical Z swaps the code's two logical states: another code.
    assert text.count('logical_z "+ZZZZZZZ"') == 4
    other = parse_module(text.replace('logical_z "+ZZZZZZZ"', 'logical_z "-ZZZZZZZ"'))
    step = lower_factories(other)
    assert not any(op.name == "qec.factory" for op in step.module.walk())
    assert verify(step).status == "VERIFIED"
