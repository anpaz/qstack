r"""Toy ISA dialect: gates named for what they do.

* ``toy.flip`` — Pauli-X under a new name.
* ``toy.mix`` — Hadamard under a new name.
* ``toy.entangle`` — CNOT under a new name.
* ``toy.skew`` — ``h; s; t; h``, a rotation by $3\pi/4$ about the X axis
  (up to a global phase). From $|0\rangle$ it reads 1 with probability
  $\sin^2(3\pi/8) \approx 0.85$; two in a row read 1 with probability 1/2.

``toy2clifford_t`` lowers every toy gate to ``cliffords`` and ``magic.t``.
"""

from __future__ import annotations

from xdsl.ir import Dialect, SSAValue
from xdsl.irdl import (
    IRDLOperation,
    irdl_op_definition,
    operand_def,
    result_def,
)

from qstack.dialect.cliffords import CX_MAT, H_MAT, S_MAT, X_MAT
from qstack.dialect.core import QubitType
from qstack.dialect.magic import T_MAT

# ``h; s; t; h`` in program order, so the matrix product reads right to left.
SKEW_MAT = H_MAT @ T_MAT @ S_MAT @ H_MAT
SKEW_MAT.setflags(write=False)


class _ToySingleQubitGateOp(IRDLOperation):
    qubit = operand_def(QubitType)
    result = result_def(QubitType)

    assembly_format = "$qubit attr-dict"

    def __init__(self, qubit: SSAValue) -> None:
        super().__init__(operands=[qubit], result_types=[QubitType()])


@irdl_op_definition
class FlipOp(_ToySingleQubitGateOp):
    """Pauli-X under the toy ISA name."""

    name = "toy.flip"

    def unitary(self):
        return X_MAT


@irdl_op_definition
class MixOp(_ToySingleQubitGateOp):
    """Hadamard under the toy ISA name."""

    name = "toy.mix"

    def unitary(self):
        return H_MAT


@irdl_op_definition
class SkewOp(_ToySingleQubitGateOp):
    r"""``h; s; t; h``: from $|0\rangle$, reads 1 with probability $\sin^2(3\pi/8)$."""

    name = "toy.skew"

    def unitary(self):
        return SKEW_MAT


@irdl_op_definition
class EntangleOp(IRDLOperation):
    """CNOT under the toy ISA name.

    Operand 0 is the control, operand 1 is the target — matches the
    legacy ``entangle q1, q2`` semantics where ``q1`` is the control.
    """

    name = "toy.entangle"

    control = operand_def(QubitType)
    target = operand_def(QubitType)
    control_out = result_def(QubitType)
    target_out = result_def(QubitType)

    assembly_format = "$control `,` $target attr-dict"

    def __init__(self, control: SSAValue, target: SSAValue) -> None:
        super().__init__(
            operands=[control, target],
            result_types=[QubitType(), QubitType()],
        )

    def unitary(self):
        return CX_MAT


Toy = Dialect(
    "toy",
    [FlipOp, MixOp, SkewOp, EntangleOp],
    [],
)
