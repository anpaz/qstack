"""Non-Clifford gates and the magic states that inject them.

``magic.t`` is the T gate and ``magic.ccx`` the Toffoli gate, which
``ccx2clifford_t`` rewrites with Clifford gates and T. ``magic.t_state``
prepares a fresh qubit in ``T|+>``, the state T-injection consumes to apply a
T gate with Clifford operations only; it is defined as ``alloc; h; t``. A
program that includes ``cliffords`` and ``magic`` and has no ``magic.ccx`` is
a Clifford+T program. Programs write the gates; only compiler passes create
the state.
"""

from __future__ import annotations

import numpy as np
from collections.abc import Sequence

from xdsl.ir import Dialect, Operation, SSAValue
from xdsl.irdl import IRDLOperation, irdl_op_definition, operand_def, result_def

from qstack.dialect.cliffords import HOp
from qstack.dialect.core import AllocOp, QubitType

_OMEGA = np.exp(1j * np.pi / 4)
T_MAT = np.array([[1.0, 0.0], [0.0, _OMEGA]], dtype=complex)
T_MAT.setflags(write=False)
CCX_MAT = np.eye(8, dtype=complex)[[0, 1, 2, 3, 4, 5, 7, 6]]
CCX_MAT.setflags(write=False)


@irdl_op_definition
class TOp(IRDLOperation):
    """The T gate, ``diag(1, e^{i pi/4})``."""

    name = "magic.t"

    qubit = operand_def(QubitType)
    result = result_def(QubitType)

    assembly_format = "$qubit attr-dict"

    def __init__(self, qubit: SSAValue) -> None:
        super().__init__(operands=[qubit], result_types=[QubitType()])

    def unitary(self) -> np.ndarray:
        return T_MAT


@irdl_op_definition
class CcxOp(IRDLOperation):
    """The Toffoli gate: X on the target when both controls are 1.

    Operands 0 and 1 are the controls and operand 2 the target, and the
    results are returned in the same order.
    """

    name = "magic.ccx"

    control0 = operand_def(QubitType)
    control1 = operand_def(QubitType)
    target = operand_def(QubitType)
    control0_out = result_def(QubitType)
    control1_out = result_def(QubitType)
    target_out = result_def(QubitType)

    assembly_format = "$control0 `,` $control1 `,` $target attr-dict"

    def __init__(self, control0: SSAValue, control1: SSAValue, target: SSAValue) -> None:
        super().__init__(operands=[control0, control1, target], result_types=[QubitType()] * 3)

    def unitary(self) -> np.ndarray:
        return CCX_MAT


@irdl_op_definition
class TStateOp(IRDLOperation):
    """Prepare a fresh qubit in the magic state ``T|+> = (|0> + e^{i pi/4}|1>)/sqrt(2)``."""

    name = "magic.t_state"

    result = result_def(QubitType)

    assembly_format = "attr-dict"

    def __init__(self) -> None:
        super().__init__(result_types=[QubitType()])

    def definition(self, operands: Sequence[SSAValue]) -> tuple[list[Operation], list[SSAValue]]:
        """A fresh qubit, then H and T: ``T H |0> = T|+>``."""
        allocation = AllocOp()
        h = HOp(allocation.result)
        t = TOp(h.result)
        return [allocation, h, t], [t.result]


Magic = Dialect("magic", [TOp, CcxOp, TStateOp], [])
