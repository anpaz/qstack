"""The logical QEC operation, with ideal identity semantics."""

from __future__ import annotations

import numpy as np
from xdsl.ir import Dialect, SSAValue
from xdsl.irdl import IRDLOperation, irdl_op_definition, operand_def, result_def

from qstack.dialect.core import QubitType

_IDENTITY = np.eye(2, dtype=complex)
_IDENTITY.setflags(write=False)


@irdl_op_definition
class SyndromeExtractionOp(IRDLOperation):
    """One round of syndrome extraction and correction on a logical qubit.

    In the ideal logical semantics the operation is the one-qubit identity.
    A code lowering implements it by measuring the code's stabilizers and
    applying the correction the syndrome selects.  The syndrome bits stay
    inside that implementation.
    """

    name = "qec.syndrome_extraction"

    qubit = operand_def(QubitType)
    result = result_def(QubitType)

    assembly_format = "$qubit attr-dict"

    def __init__(self, qubit: SSAValue) -> None:
        super().__init__(operands=[qubit], result_types=[QubitType()])

    def unitary(self) -> np.ndarray:
        return _IDENTITY


QEC = Dialect("qec", [SyndromeExtractionOp], [])
