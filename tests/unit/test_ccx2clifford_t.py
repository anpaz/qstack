"""Tests for the ccx to Clifford+T lowering."""

import itertools

import numpy as np
import pytest

from qstack.dialect.magic import CCX_MAT
from qstack.passes import lower_ccx_to_clifford_t
from qstack.runtime import Machine
from qstack.surface import compile_syrup
from qstack.verification import installed_rule_backends


def _program(inputs):
    flips = " ".join(f"x q[{i}];" for i, bit in enumerate(inputs) if bit)
    return compile_syrup(f"""syrup 0.1;
        include "qstack/cliffords.inc";
        include "qstack/magic.inc";
        qubit[3] q; bit[3] c;
        {flips}
        ccx q[0], q[1], q[2];
        measure q[0] -> c[0]; measure q[1] -> c[1]; measure q[2] -> c[2];""")


def test_matrix_flips_the_target_when_both_controls_are_one() -> None:
    for a, b, t in itertools.product((0, 1), repeat=3):
        column = CCX_MAT[:, 4 * a + 2 * b + t]
        assert np.argmax(np.abs(column)) == 4 * a + 2 * b + (t ^ (a & b))


@pytest.mark.parametrize("inputs", list(itertools.product((0, 1), repeat=3)))
def test_source_and_lowered_program_compute_the_toffoli(inputs) -> None:
    a, b, t = inputs
    expected = (a, b, t ^ (a & b))
    source = _program(inputs)
    lowered = lower_ccx_to_clifford_t(source)
    names = {op.name for op in lowered.module.walk()}
    assert "magic.ccx" not in names and "magic.t" in names
    for module in (source, lowered):
        assert dict(Machine(num_qubits=3).eval(module, shots=20).histogram()) == {expected: 20}


@pytest.mark.skipif(
    "quivalence" not in {backend.name for backend in installed_rule_backends()}, reason="needs Quivalence"
)
def test_lowering_verifies() -> None:
    lowered = lower_ccx_to_clifford_t(_program((1, 1, 0)))
    assert lowered.report.status == "VERIFIED"
