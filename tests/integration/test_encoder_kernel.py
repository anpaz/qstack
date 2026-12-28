"""The encoder kernel a code pass adds for each preparation it cannot build in the code."""

from collections import Counter
from dataclasses import replace

import numpy as np
import pytest

from qstack.compilation import module_text, parse_module
from qstack.dialect.cliffords import ZOp
from qstack.dialect.core import CallOp
from qstack.encoding import Encoding, encoder
from qstack.passes import (
    SteaneLowering,
    lower_cliffords_to_atoms,
    lower_cliffords_to_h2,
    lower_t_injection,
)
from qstack.passes import base
from qstack.passes.rep3_bit import Rep3BitLowering
from qstack.passes.rep3_phase import Rep3PhaseLowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_syrup
from qstack.verification import VerificationError, installed_rule_backends
from qstack.verification.verifier import _check_step
from tests.support import FOUR_T, require_backends, steane_step, verdict_of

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
    gates = encoder(encoding)
    assert {gate for gate, _ in gates} <= {"H", "S", "Z", "CX"}
    rng = np.random.default_rng(7)
    for _ in range(3):
        seed = rng.normal(size=2) + 1j * rng.normal(size=2)
        seed /= np.linalg.norm(seed)
        assert abs(
            np.vdot(encoding.encode_state(seed), _encode(gates, seed, encoding.physical_qubits))
        ) == pytest.approx(1.0)


def _names(ops):
    return Counter(op.name for op in ops)


def test_each_magic_state_is_prepared_unencoded_then_encoded_by_one_kernel():
    step = steane_step(CallbackRegistry())
    text = module_text(step.module)
    assert module_text(parse_module(text)) == text
    kernels = {op.sym_name.data: op for op in step.module.body.ops if hasattr(op, "body")}
    kernel = kernels["__qstack_encode_2"]
    assert not any(name.startswith("__qstack_encode") and name != "__qstack_encode_2" for name in kernels)
    calls = [
        op
        for op in step.module.walk()
        if isinstance(op, CallOp) and op.callee.root_reference.data == "__qstack_encode_2"
    ]
    assert len(calls) == 4
    assert all(call.arguments[0].owner.name == "magic.t_state" for call in calls)
    assert not any(op.name.startswith("qec.") for op in step.module.walk())
    gates = encoder(SteaneLowering.encoding)
    expected = Counter({"qstack.alloc": 6, "qstack.return": 1})
    expected.update(f"cliffords.{gate.lower()}" for gate, _ in gates)
    assert _names(kernel.body.block.ops) == expected


def test_the_atoms_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_atoms(lower_t_injection(compile_syrup(FOUR_T), registry))
    assert _check_step(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "atoms.sx", "atoms.rz"]
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(20)} == {(1,)}


def test_the_h2_lowering_builds_an_unencoded_magic_state():
    _require_quivalence()
    registry = CallbackRegistry()
    step = lower_cliffords_to_h2(lower_t_injection(compile_syrup(FOUR_T), registry))
    assert _check_step(step).status == "VERIFIED"
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "preparation")
    assert [op.name for op in rule.target.operations] == ["qstack.alloc", "h2.u1"]
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(20)} == {(1,)}


@pytest.mark.parametrize("change", ["another-code", "a-gate-before-encoding"])
def test_a_wrong_encoding_of_a_magic_state_is_refuted(change, monkeypatch):
    require_backends("pauliverse")
    if change == "another-code":
        # Flipping the sign of logical Z swaps the code's two logical states: another code.
        flipped = replace(SteaneLowering.encoding, logical_z="-" + SteaneLowering.encoding.logical_z[1:])
        monkeypatch.setattr(base, "encoder", lambda encoding: encoder(flipped))
    else:
        lower = base.LoweringPass.lower_preparation

        def tampered(self, source, operands, context):
            (preparation, *calls), bundles, kind = lower(self, source, operands, context)
            z = ZOp(preparation.results[0])
            for call in calls:
                call.operands = [z.result]
            return [preparation, z, *calls], bundles, kind

        monkeypatch.setattr(base.LoweringPass, "lower_preparation", tampered)
    with pytest.raises(VerificationError) as refused:
        steane_step(CallbackRegistry())
    step = refused.value.result
    report = _check_step(step, cache=False)
    assert report.status == "REFUTED"
    verdict = verdict_of(report, step, "encoder")
    assert verdict.status == "REFUTED"
    if change == "another-code":
        assert verdict.backend == "pauliverse" and "does not encode every state" in verdict.detail
    else:
        assert verdict.backend == "structural"
        assert verdict.detail == "an encoder rule's target must begin with its source preparation, unencoded"
