"""End-to-end parity pipelines ending in the H2-native dialect."""

from qstack.dialect.cliffords import CxOp, CzOp, HOp, SOp, XOp, YOp, ZOp
from qstack.dialect.h2 import RzOp, U1Op, ZzOp
from qstack.passes import (
    inject_syndrome_extraction,
    lower_encodings,
    lower_factories,
    lower_steane,
    lower_t_injection,
)
from qstack.passes.cliffords2h2 import lower_cliffords_to_h2
from qstack.passes.rep3_bit import lower_rep3_bit
from qstack.passes.rep3_phase import lower_rep3_phase
from qstack.passes.toy2clifford_t import lower_toy_to_clifford_t
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module
from tests.support import prepare_one_example, require_backends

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

_FLIP = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

qubit[1] q;
bit[1] c;
x q[0];
measure q[0] -> c[0];
"""


def _has_cliffords(module) -> bool:
    return any(isinstance(op, (CxOp, CzOp, HOp, SOp, XOp, YOp, ZOp)) for op in module.walk())


def test_toy_to_clifford_t_to_h2_executes_bell_program() -> None:
    module = lower(parse(_TOY_BELL))
    module = lower_toy_to_clifford_t(module)
    module = lower_cliffords_to_h2(module)
    validate_module(module)

    assert not _has_cliffords(module)
    assert any(isinstance(op, (U1Op, RzOp, ZzOp)) for op in module.walk())

    histogram = dict(Machine(num_qubits=2).eval(module, shots=2000).histogram())
    assert set(histogram) <= {(0, 0), (1, 1)}
    for outcome in ((0, 0), (1, 1)):
        assert 800 < histogram.get(outcome, 0) < 1200


def test_rep3_to_h2_executes() -> None:
    registry = CallbackRegistry()
    module = lower_rep3_bit(lower(parse(_FLIP)), registry)
    module = lower_cliffords_to_h2(module)
    validate_module(module)

    results = Machine(num_qubits=3, registry=registry).eval(module, shots=100)
    assert all(result == [1] for result in results)
    assert not _has_cliffords(module)


def test_repeated_rep3_to_h2_executes() -> None:
    registry = CallbackRegistry()
    module = lower_rep3_bit(lower_rep3_bit(lower(parse(_FLIP)), registry), registry)
    module = lower_cliffords_to_h2(module)
    validate_module(module)

    results = Machine(num_qubits=9, registry=registry).eval(module, shots=20)
    assert all(result == [1] for result in results)
    assert not _has_cliffords(module)


def test_rep3_bit_plus_phase_to_h2_executes() -> None:
    registry = CallbackRegistry()
    module = lower_rep3_phase(lower_rep3_bit(lower(parse(_FLIP)), registry), registry)
    module = lower_cliffords_to_h2(module)
    validate_module(module)

    results = Machine(num_qubits=9, registry=registry).eval(module, shots=20)
    assert all(result == [1] for result in results)
    assert not _has_cliffords(module)


def test_prepare_one_through_steane_to_h2_verifies_and_runs() -> None:
    require_backends("pauliverse", "quivalence")
    registry = CallbackRegistry()
    registry.selector("repeat_until_one")(lambda bits: "0" if bits[0] == 1 else "1")
    step = lower_t_injection(prepare_one_example(), registry)
    step = lower_steane(inject_syndrome_extraction(step), registry)
    h2 = lower_cliffords_to_h2(lower_encodings(lower_factories(step)))

    assert h2.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert h2.report.status == "VERIFIED"
    assert not _has_cliffords(h2.module)
    assert not any(op.name.startswith(("magic.", "qec.")) for op in h2.module.walk())
    assert Machine(num_qubits=15, registry=registry).single_shot(h2) == [1]
