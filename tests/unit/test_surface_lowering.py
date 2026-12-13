"""Lowering rules from docs/openqasm-surface-design.md §4.6-4.8: every qubit
parameter is returned, measuring one substitutes a fresh |0>, and every
qubit or bit that comes into existence in a body must be consumed before it
ends.
"""

import pytest
from lark.exceptions import UnexpectedInput
from xdsl.dialects.builtin import ModuleOp

from qstack.dialect.core import AllocOp, DecoderOp, KernelOp, SelectorOp
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.surface.parser import parse
from qstack.validation import validate_module


def _module(src: str) -> ModuleOp:
    module = compile_qasm(src)
    assert isinstance(module, ModuleOp)
    return module


def _allocations(kernel: KernelOp) -> int:
    """The number of qubits a kernel allocates: its qstack.alloc operations."""
    return sum(isinstance(op, AllocOp) for op in kernel.body.block.ops)


def _kernel(module: ModuleOp, name: str) -> KernelOp:
    return next(op for op in module.body.ops if isinstance(op, KernelOp) and op.sym_name.data == name)


WRAPPER = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

def flip(qubit q) {
  x q;
}

def wrapper(qubit q) {
  flip(q);
}

qubit[1] q;
bit[1] c;
wrapper(q[0]);
measure q[0] -> c[0];
"""


def test_wrapper_def_threads_a_call_result_back_out() -> None:
    """A def whose body is just a call to another def still returns its parameter."""

    module = _module(WRAPPER)
    wrapper = _kernel(module, "wrapper")
    assert len(wrapper.input_types) == 1
    assert len(wrapper.declared_result_types) == 1
    validate_module(module)

    hist = dict(Machine(num_qubits=4, registry=CallbackRegistry()).eval(module, shots=200).histogram())
    assert hist == {(1,): 200}


SWITCH_MEASURE = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

extern choose(bit) -> int;

def switch_measure(qubit a, qubit b) {
  bit flag;
  h a;
  measure a -> flag;
  switch (choose(flag)) {
    case 0 { }
    case 1 {
      bit extra;
      measure b -> extra;
      switch (choose(extra)) {
        case 0 { }
        case 1 { }
      }
    }
  }
}

qubit[2] q;
bit[2] c;
switch_measure(q[0], q[1]);
measure q[0] -> c[0];
measure q[1] -> c[1];
"""


def test_switch_case_measuring_a_live_qubit_gets_a_reset() -> None:
    """Every qubit threaded through a switch is a case kernel's "parameter":

    measuring one inside a case body substitutes a fresh |0>, exactly as
    measuring a def's own qubit parameter does.
    """

    module = _module(SWITCH_MEASURE)
    validate_module(module)
    case_kernels = [
        op for op in module.body.ops if isinstance(op, KernelOp) and op.sym_name.data.startswith("__qstack_case_")
    ]
    assert case_kernels
    assert any(_allocations(kernel) >= 1 for kernel in case_kernels)


REPEATED_MEASUREMENT = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

extern choose2(bit, bit) -> int;

def measure_twice(qubit a) {
  bit m1;
  bit m2;
  measure a -> m1;
  measure a -> m2;
  switch (choose2(m1, m2)) {
    case 0 { }
  }
}

qubit[1] q;
bit[1] c;
measure_twice(q[0]);
measure q[0] -> c[0];
"""


def test_repeated_measurement_of_a_parameter_allocates_one_replacement_each_time() -> None:
    module = _module(REPEATED_MEASUREMENT)
    validate_module(module)
    measure_twice = _kernel(module, "measure_twice")
    assert _allocations(measure_twice) == 2


UNUSED_DECLARATION = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

def with_spare(qubit q) {
  qubit[1] spare;
  x q;
}

qubit[1] q;
bit[1] c;
with_spare(q[0]);
measure q[0] -> c[0];
"""


def test_unreferenced_qubit_declaration_is_omitted_from_allocation() -> None:
    """A declared-but-untouched qubit never enters the IR at all."""

    module = _module(UNUSED_DECLARATION)
    with_spare = _kernel(module, "with_spare")
    assert _allocations(with_spare) == 0
    validate_module(module)


def test_unmeasured_local_ancilla_is_a_compile_error() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

def leaves_ancilla(qubit q) {
  qubit[1] anc;
  x anc[0];
}

qubit[1] q;
bit[1] c;
leaves_ancilla(q[0]);
measure q[0] -> c[0];
"""
    with pytest.raises(ValueError, match="anc\\[0\\].*measured"):
        _module(source)


def test_unconsumed_bit_is_a_compile_error() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

def leaves_bit(qubit q) {
  bit m;
  measure q -> m;
}

qubit[1] q;
bit[1] c;
leaves_bit(q[0]);
measure q[0] -> c[0];
"""
    with pytest.raises(ValueError, match="m.*never consumed"):
        _module(source)


def test_unmeasured_top_level_qubit_is_a_compile_error() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

qubit[1] q;
bit[1] c;
h q[0];
"""
    with pytest.raises(ValueError, match="q\\[0\\].*measured"):
        _module(source)


# ----------------------------------------------------------------------
# for, decoder calls, measurement plus reset, and qubits in any block


def _registry() -> CallbackRegistry:
    registry = CallbackRegistry()

    @registry.selector("flip_if")
    def _flip_if(bits: tuple[int, ...]) -> str:
        return str(bits[0])

    @registry.decoder("majority")
    def _majority(bits: tuple[int, ...]) -> int:
        return int(sum(bits) >= 2)

    return registry


def _run(module: ModuleOp, shots: int = 200) -> dict:
    return dict(Machine(num_qubits=8, registry=_registry()).eval(module, shots=shots).histogram())


REPETITION = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

extern majority(bit, bit, bit) -> bit;

qubit[3] q;
bit[3] c;
x q[0];
for int i in [1:2] { cx q[0], q[i]; }
for int i in {0, 1, 2} { measure q[i] -> c[i]; }
bit b = majority(c[0], c[1], c[2]);
"""


def test_for_is_unrolled_and_a_decoder_call_lowers_to_decode() -> None:
    module = _module(REPETITION)
    validate_module(module)
    main = _kernel(module, "main")
    names = [op.name for op in main.body.block.ops]
    assert names.count("cliffords.cx") == 2
    assert names.count("qstack.measure") == 3
    assert names.count("qstack.decode") == 1
    assert len(main.declared_result_types) == 1
    assert _run(module) == {(1,): 200}


def test_for_range_with_a_step_is_inclusive() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[5] q;
bit[5] c;
for int i in [0:2:4] { x q[i]; }
for int i in [0:4] { measure q[i] -> c[i]; }
"""
    module = _module(source)
    validate_module(module)
    assert _run(module) == {(1, 0, 1, 0, 1): 200}


def test_measuring_a_local_and_using_it_again_allocates_a_fresh_qubit() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q;
bit[2] c;
x q[0];
measure q[0] -> c[0];
measure q[0] -> c[1];
"""
    module = _module(source)
    validate_module(module)
    assert _allocations(_kernel(module, "main")) == 2
    # The second measurement sees the fresh |0>, not the measured state.
    assert _run(module) == {(1, 0): 200}


ARM_QREG = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";

extern flip_if(bit) -> int;

def f(qubit q) {
  qubit[1] a;
  bit m;
  x a[0];
  measure a[0] -> m;
  switch (flip_if(m)) {
    case 0 { }
    case 1 {
      qubit[1] t;
      bit k;
      x t[0];
      cx t[0], q;
      measure t[0] -> k;
      switch (flip_if(k)) { case 0 { } case 1 { } }
    }
  }
}

qubit[1] q;
bit[1] c;
f(q[0]);
measure q[0] -> c[0];
"""


def test_a_switch_arm_can_declare_its_own_qubits() -> None:
    module = _module(ARM_QREG)
    validate_module(module)
    assert _allocations(_kernel(module, "__qstack_case_1_2")) == 1
    assert _run(module) == {(1,): 200}


def test_a_qubit_measured_before_a_switch_can_be_used_in_an_arm() -> None:
    """The measured name holds a fresh |0>, which the switch passes to its arms."""

    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
extern flip_if(bit) -> int;
def f(qubit q) {
  bit m;
  x q;
  measure q -> m;
  switch (flip_if(m)) { case 0 { } case 1 { x q; } }
}
qubit[1] q;
bit[1] c;
f(q[0]);
measure q[0] -> c[0];
"""
    module = _module(source)
    validate_module(module)
    assert _run(module) == {(1,): 200}


def test_a_measured_qubit_not_used_again_is_retired() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q;
bit[2] c;
x q[0];
measure q[0] -> c[0];
measure q[1] -> c[1];
"""
    module = _module(source)
    validate_module(module)
    assert _allocations(_kernel(module, "main")) == 2


def test_an_ancilla_used_only_inside_an_arm_must_be_declared_there() -> None:
    # a[0] is replaced after its measurement and used in an arm, so it passes
    # through the switch and comes back unmeasured.
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
extern flip_if(bit) -> int;
def f(qubit q) {
  qubit[1] a;
  bit m;
  cx q, a[0];
  measure a[0] -> m;
  switch (flip_if(m)) {
    case 0 { }
    case 1 { x a[0]; x q; }
  }
}
qubit[1] q;
bit[1] c;
f(q[0]);
measure q[0] -> c[0];
"""
    with pytest.raises(ValueError, match="a\\[0\\].*measured.*came back from a switch.*declared there"):
        _module(source)


def test_while_does_not_parse() -> None:
    # A loop whose length depends on measurements is a recursive def.
    with pytest.raises(UnexpectedInput):
        parse("QSTACKQASM 0.1;\nextern s(bit) -> int;\nbit m;\nwhile (s(m)) { }\n")


def test_a_qubit_declared_in_a_for_body_is_local_to_each_iteration() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q;
bit[3] c;
for int i in [0:1] {
  qubit[1] t;
  x t[0];
  cx t[0], q[0];
  measure t[0] -> c[i];
}
measure q[0] -> c[2];
"""
    module = _module(source)
    validate_module(module)
    assert _allocations(_kernel(module, "main")) == 3
    assert _run(module) == {(1, 1, 0): 200}


def test_single_qubits_and_bits_are_declared_without_a_size() -> None:
    source = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
def flip(qubit q) { x q; }
qubit q;
bit m;
flip(q);
measure q -> m;
"""
    module = _module(source)
    validate_module(module)
    assert _run(module) == {(1,): 200}


_HEADER = """
QSTACKQASM 0.1;
include "qstack/cliffords.inc";
extern to_int(bit) -> int;
def flip(qubit q) { x q; }
qubit q;
bit m;
"""


@pytest.mark.parametrize(
    ("statements", "message"),
    [
        ("flip q; measure q -> m;", "called as flip"),
        ("x(q); measure q -> m;", "x, a gate, is applied without parentheses"),
        ("nope(q); measure q -> m;", "nope is not a def"),
        ("flip(q, q); measure q -> m;", "expects 1 qubits, got 2"),
    ],
)
def test_misused_defs_gates_and_selectors_are_compile_errors(statements: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _module(_HEADER + statements)


def test_the_result_type_decides_the_callback_kind() -> None:
    module = _module(
        "QSTACKQASM 0.1;\nextern s(bit) -> int;\nextern d(bit, bit) -> bit;\nqubit q;\nbit m;\nmeasure q -> m;\n"
    )
    callbacks = [(type(op), op.sym_name.data) for op in module.body.ops if isinstance(op, (SelectorOp, DecoderOp))]
    assert callbacks == [(SelectorOp, "s"), (DecoderOp, "d")]


def test_an_extern_returns_bit_or_int() -> None:
    with pytest.raises(NotImplementedError, match="result must be bit \\(a decoder\\) or int \\(a selector\\)"):
        _module("QSTACKQASM 0.1;\nextern s(bit) -> qubit;\n")


def test_an_extern_declared_bool_does_not_parse() -> None:
    with pytest.raises(UnexpectedInput):
        parse("QSTACKQASM 0.1;\nextern s(bit) -> bool;\n")


@pytest.mark.parametrize(
    ("declaration", "statements", "message"),
    [
        (
            "extern d(bit) -> bit;",
            "switch (d(m)) { case 0 { } }",
            "@d is not a declared selector \\(an extern that returns int\\)",
        ),
        ("extern s(bit) -> int;", "bit b = s(m);", "@s is not a declared decoder \\(an extern that returns bit\\)"),
    ],
)
def test_a_callback_is_used_as_its_result_type_says(declaration: str, statements: str, message: str) -> None:
    source = f'QSTACKQASM 0.1;\ninclude "qstack/cliffords.inc";\n{declaration}\nqubit q;\nbit m;\nmeasure q -> m;\n{statements}\n'
    with pytest.raises(ValueError, match=message):
        _module(source)


@pytest.mark.parametrize("declaration", ["qreg q[1];", "creg c[1];"])
def test_openqasm_2_declarations_are_rejected(declaration: str) -> None:
    with pytest.raises(NotImplementedError, match="unknown apply target"):
        _module(f"QSTACKQASM 0.1;\n{declaration}\n")
