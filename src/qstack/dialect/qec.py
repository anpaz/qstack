"""Operations of quantum error correction: syndrome extraction, factories and encoders."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from xdsl.dialects.builtin import ArrayAttr, StringAttr
from xdsl.ir import Dialect, Operation, SSAValue
from xdsl.irdl import (
    IRDLOperation,
    irdl_op_definition,
    operand_def,
    prop_def,
    result_def,
    var_operand_def,
    var_result_def,
)
from xdsl.utils.exceptions import VerifyException

from qstack.dialect.core import DerivedOp, QubitType, is_preparation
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


def _code_properties(encoding: Encoding) -> dict[str, ArrayAttr | StringAttr]:
    """The properties that spell out a stabilizer code."""
    return {
        "stabilizers": ArrayAttr([StringAttr(word) for word in encoding.stabilizers]),
        "logical_x": StringAttr(encoding.logical_x),
        "logical_z": StringAttr(encoding.logical_z),
    }


def _code(op: IRDLOperation) -> Encoding:
    words = tuple(word.data for word in op.stabilizers.data)
    return Encoding(len(words) + 1, words, op.logical_x.data, op.logical_z.data)


@irdl_op_definition
class FactoryOp(IRDLOperation):
    """A factory for a logical preparation's state, encoded in a stabilizer code.

    An encoding pass that cannot build a preparation's state from Clifford
    operations emits a factory instead, for a later pass to implement.
    ``preparation`` names the logical preparation, and the properties spell
    out the code.  The factory is defined as the named preparation, unencoded,
    followed by ``qec.encode`` in the factory's code: it prepares ``E|psi>``
    on one bundle of physical qubits per logical result, where ``|psi>`` is
    the preparation's state.  That definition is not fault tolerant; another
    implementation of a factory, such as distillation, is not its definition.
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
            properties={"preparation": StringAttr(preparation), **_code_properties(encoding)},
            result_types=[[QubitType()] * (logical_qubits * encoding.physical_qubits)],
        )

    @property
    def encoding(self) -> Encoding:
        return _code(self)

    def verify_(self) -> None:
        try:
            encoding = self.encoding
        except ValueError as exc:
            raise VerifyException(f"{self.name}: {exc}") from exc
        if not self.results_ or len(self.results_) % encoding.physical_qubits:
            raise VerifyException(f"{self.name} must return whole bundles of {encoding.physical_qubits} qubits")

    def definition(self, operands: Sequence[SSAValue]) -> tuple[list[Operation], list[SSAValue]]:
        """The named preparation, unencoded, then ``qec.encode`` on its qubits in this factory's code."""
        from qstack.dialect.registry import get_isa_op

        isa, _, name = self.preparation.data.partition(".")
        op_type = get_isa_op(isa, name)
        preparation = (
            op_type() if issubclass(op_type, DerivedOp) and not op_type.get_irdl_definition().operands else None
        )
        if not is_preparation(preparation):
            raise ValueError(f"{self.preparation.data} is not a preparation")
        if len(preparation.results) * self.encoding.physical_qubits != len(self.results_):
            raise ValueError(f"{self.preparation.data} prepares a different number of logical qubits")
        encode = EncodeOp(preparation.results, self.encoding)
        return [preparation, encode], list(encode.results)


@irdl_op_definition
class EncodeOp(IRDLOperation):
    """Encode each unencoded input qubit into one bundle of a stabilizer code.

    The operation applies ``E`` to each input, where ``E`` maps ``|0>`` to
    the code's logical zero, the state every stabilizer and logical Z fix,
    and ``|1>`` to logical X applied to it.  Bundle ``b`` holds the state of
    input ``b``.  Its meaning is given by the code, not by a definition: many
    circuits apply ``E``, and a pass that replaces the operation with one
    claims an encoder rule, which a backend checks for every input state.
    """

    name = "qec.encode"

    stabilizers = prop_def(ArrayAttr[StringAttr])
    logical_x = prop_def(StringAttr)
    logical_z = prop_def(StringAttr)
    qubits = var_operand_def(QubitType)
    results_ = var_result_def(QubitType)

    assembly_format = (
        "$qubits `stabilizers` $stabilizers `logical_x` $logical_x `logical_z` $logical_z attr-dict "
        "`:` type($qubits) `->` type($results_)"
    )

    def __init__(self, qubits: Sequence[SSAValue], encoding: Encoding) -> None:
        super().__init__(
            operands=[list(qubits)],
            properties=_code_properties(encoding),
            result_types=[[QubitType()] * (len(qubits) * encoding.physical_qubits)],
        )

    @property
    def encoding(self) -> Encoding:
        return _code(self)

    def verify_(self) -> None:
        try:
            encoding = self.encoding
        except ValueError as exc:
            raise VerifyException(f"{self.name}: {exc}") from exc
        if not self.qubits or len(self.results_) != len(self.qubits) * encoding.physical_qubits:
            raise VerifyException(f"{self.name} must return one bundle of {encoding.physical_qubits} qubits per input")


QEC = Dialect("qec", [SyndromeExtractionOp, FactoryOp, EncodeOp], [])
