"""Operations of quantum error correction: syndrome extraction."""

from __future__ import annotations

import numpy as np
from xdsl.ir import Dialect, SSAValue
from xdsl.irdl import (
    IRDLOperation,
    irdl_op_definition,
    operand_def,
    result_def,
)

from qstack.dialect.core import QubitType

_IDENTITY = np.eye(2, dtype=complex)
_IDENTITY.setflags(write=False)


@irdl_op_definition
class SyndromeExtractionOp(IRDLOperation):
    """One round of syndrome extraction and correction on a logical qubit.

    In the ideal logical semantics the operation is the one-qubit identity.
    A round measures every check of the code once and applies the correction
    the syndrome selects.  A code lowering may split the round by kind of
    check: the CSS lowerings measure the Z checks and correct, then the X
    checks and correct.  The syndrome bits stay inside that implementation.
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
