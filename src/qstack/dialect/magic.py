"""Non-Clifford gates and the magic states that inject them.

``magic.t`` is the T gate. ``magic.t_state`` prepares a fresh qubit in
``T|+>``, the state T-injection consumes to apply a T gate with Clifford
operations only. A program that includes ``cliffords`` and ``magic`` is a
Clifford+T program. Programs write the gate; only compiler passes create the
state.
"""

from __future__ import annotations

import numpy as np
from xdsl.ir import Dialect, SSAValue
from xdsl.irdl import IRDLOperation, irdl_op_definition, operand_def, result_def

from qstack.dialect.core import QubitType

_OMEGA = np.exp(1j * np.pi / 4)
T_MAT = np.array([[1.0, 0.0], [0.0, _OMEGA]], dtype=complex)
T_MAT.setflags(write=False)
T_STATE = np.array([1.0, _OMEGA], dtype=complex) / np.sqrt(2)
T_STATE.setflags(write=False)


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
class TStateOp(IRDLOperation):
    """Prepare a fresh qubit in the magic state ``T|+> = (|0> + e^{i pi/4}|1>)/sqrt(2)``."""

    name = "magic.t_state"

    result = result_def(QubitType)

    assembly_format = "attr-dict"

    def __init__(self) -> None:
        super().__init__(result_types=[QubitType()])

    def state(self) -> np.ndarray:
        return T_STATE


Magic = Dialect("magic", [TOp, TStateOp], [])
