"""The logical QEC operation, with ideal identity semantics."""

from __future__ import annotations

import numpy as np
from xdsl.dialects.builtin import ArrayAttr, StringAttr
from xdsl.ir import Dialect, SSAValue
from xdsl.irdl import IRDLOperation, irdl_op_definition, operand_def, prop_def, result_def, var_result_def
from xdsl.utils.exceptions import VerifyException

from qstack.dialect.core import PreparationOp, QubitType
from qstack.encoding import Encoding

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


@irdl_op_definition
class FactoryOp(IRDLOperation):
    """A factory for a logical preparation's state, encoded in a stabilizer code.

    An encoding pass that cannot build a preparation's state from Clifford
    operations emits a factory instead, for a later pass to implement.
    ``preparation`` names the logical preparation, and the properties spell
    out the code.  The operation prepares ``E|psi>`` on one bundle of
    physical qubits per logical result, where ``|psi>`` is the logical
    preparation's state and ``E`` maps ``|0>`` to the code's logical zero and
    ``|1>`` to logical X applied to it.
    """

    name = "qec.factory"

    preparation = prop_def(StringAttr)
    stabilizers = prop_def(ArrayAttr[StringAttr])
    logical_x = prop_def(StringAttr)
    logical_z = prop_def(StringAttr)
    results_ = var_result_def(QubitType)

    assembly_format = "$preparation `stabilizers` $stabilizers `logical_x` $logical_x `logical_z` $logical_z attr-dict `:` type($results_)"

    def __init__(self, preparation: str, encoding: Encoding, logical_qubits: int) -> None:
        super().__init__(
            properties={
                "preparation": StringAttr(preparation),
                "stabilizers": ArrayAttr([StringAttr(word) for word in encoding.stabilizers]),
                "logical_x": StringAttr(encoding.logical_x),
                "logical_z": StringAttr(encoding.logical_z),
            },
            result_types=[[QubitType()] * (logical_qubits * encoding.physical_qubits)],
        )

    @property
    def encoding(self) -> Encoding:
        words = tuple(word.data for word in self.stabilizers.data)
        return Encoding(len(words) + 1, words, self.logical_x.data, self.logical_z.data)

    def verify_(self) -> None:
        try:
            encoding = self.encoding
        except ValueError as exc:
            raise VerifyException(f"{self.name}: {exc}") from exc
        if not self.results_ or len(self.results_) % encoding.physical_qubits:
            raise VerifyException(f"{self.name} must return whole bundles of {encoding.physical_qubits} qubits")

    def state(self) -> np.ndarray:
        from qstack.dialect.registry import get_isa_op

        isa, _, name = self.preparation.data.partition(".")
        op_type = get_isa_op(isa, name)
        if not issubclass(op_type, PreparationOp):
            raise ValueError(f"{self.preparation.data} is not a preparation")
        state = np.asarray(op_type().state(), dtype=complex)
        if len(state) != 2 ** (len(self.results_) // self.encoding.physical_qubits):
            raise ValueError(f"{self.preparation.data} prepares a different number of logical qubits")
        return self.encoding.encode_state(state)


QEC = Dialect("qec", [SyndromeExtractionOp, FactoryOp], [])
