"""Tests for the toy → Clifford+T lowering pass."""

from qstack.dialect.toy import MixOp
from qstack.passes.toy2clifford_t import lower_toy_to_clifford_t
from qstack.runtime import Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module
from qstack.verification import verify
from tests.support import UnitaryBackend

_TOY_BELL = """
QSTACKQASM 0.1;
include "qstack/toy.inc";

qubit[2] q;
bit[2] c;
mix q[0];
entangle q[0], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
"""

_TOY_SKEW = """
QSTACKQASM 0.1;
include "qstack/toy.inc";

qubit[1] q;
bit[1] c;
skew q[0];
measure q[0] -> c[0];
"""


def _all_ops(module):
    seen = []
    for fn in module.body.ops:
        for op in _walk(fn):
            seen.append(op)
    return seen


def _walk(op):
    yield op
    for region in op.regions:
        for block in region.blocks:
            for inner in block.ops:
                yield from _walk(inner)


def _gate_names(module):
    return [op.name for op in _all_ops(module) if op.name.split(".")[0] in {"toy", "cliffords", "magic"}]


def test_toy_bell_lowers_with_toy_ops() -> None:
    module = lower(parse(_TOY_BELL))
    types = {type(op).__name__ for op in _all_ops(module)}
    assert "MixOp" in types
    assert "EntangleOp" in types


def test_toy_to_clifford_t_replaces_supported_ops() -> None:
    module = lower(parse(_TOY_BELL))
    compiled = lower_toy_to_clifford_t(module)
    types = {type(op).__name__ for op in _all_ops(compiled)}
    assert "MixOp" not in types
    assert "FlipOp" not in types
    assert "EntangleOp" not in types
    assert "HOp" in types
    assert "CxOp" in types
    assert any(isinstance(op, MixOp) for op in _all_ops(module))


def test_compiled_module_still_verifies_and_runs() -> None:
    module = lower_toy_to_clifford_t(lower(parse(_TOY_BELL)))
    validate_module(module)
    hist = dict(Machine(num_qubits=4).eval(module, shots=2000).histogram())
    # Same bell distribution as the original toy program.
    assert set(hist.keys()) <= {(0, 0), (1, 1)}
    for key in [(0, 0), (1, 1)]:
        assert (
            800 < hist.get(key, 0) < 1200
        ), f"Clifford+T-compiled Bell outcome {key} count {hist.get(key, 0)} outside [800, 1200]"


def test_skew_lowers_to_h_s_t_h_and_verifies() -> None:
    result = lower_toy_to_clifford_t(lower(parse(_TOY_SKEW)))
    assert _gate_names(result.module) == ["cliffords.h", "cliffords.s", "magic.t", "cliffords.h"]
    assert verify(result, backends=(UnitaryBackend(),)).status == "VERIFIED"


def test_skew_reads_one_with_probability_sin_squared_3pi_over_8() -> None:
    for module in (lower(parse(_TOY_SKEW)), lower_toy_to_clifford_t(lower(parse(_TOY_SKEW))).module):
        hist = dict(Machine(num_qubits=2).eval(module, shots=4000).histogram())
        p1 = hist.get((1,), 0) / 4000
        assert 0.82 < p1 < 0.89, f"P(1) = {p1}, expected about 0.854"
