"""Lower Clifford kernels into the seven-qubit Steane representation.

Each source qubit becomes an ordered group of seven target qubits.  Fresh
groups are prepared as encoded logical zero and Clifford gates act transversally;
logical S is S then Z on every qubit.  A preparation, such as a magic state,
becomes a ``qec.factory`` for a later pass to implement.
Each logical syndrome extraction measures the Z checks and then the X checks,
applying the correction each syndrome selects.  Measurement produces seven
physical bits and returns one decoded logical bit.

Syndrome extraction and correction are emitted as private helper kernels.  For
each kind of check, a selector chooses the correction kernel from its three-bit
syndrome, while a decoder converts physical measurement results to the source
program's bit.
Each pass invocation creates its own declarations and helper symbols.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from xdsl.ir import SSAValue

from qstack.dialect.cliffords import CxOp, HOp, SOp, XOp, ZOp
from qstack.dialect.core import DecodeOp, DecoderOp, MeasureOp
from qstack.encoding import Encoding
from qstack.passes.base import (
    LoweringContext,
    PassError,
    require_qubit_group,
)
from qstack.passes.contracts import QubitGroup
from qstack.passes.stabilizer_code import StabilizerCodePass, syndrome_table
from qstack.runtime.registry import CallbackRegistry

logger = logging.getLogger("qstack")
_WIDTH = 7
_FAMILY = "steane"
_DECODER_IMPLEMENTATION = f"{_FAMILY}:decode"

# Each tuple is the support of one parity check.  Their order determines both
# the three returned syndrome bits and the keys in _SYNDROME_TABLE.
_STABILIZER_SUPPORTS = ((0, 1, 3, 4), (0, 2, 3, 5), (1, 2, 3, 6))
_STEANE_ENCODING = Encoding(
    _WIDTH,
    tuple(
        "+" + "".join(pauli if index in support else "I" for index in range(_WIDTH))
        for pauli in ("X", "Z")
        for support in _STABILIZER_SUPPORTS
    ),
    "+" + "X" * _WIDTH,
    "+" + "Z" * _WIDTH,
)
_SYNDROME_TABLE = syndrome_table(_STABILIZER_SUPPORTS, _WIDTH)

# The encoding circuit for logical zero: put the generator qubits in
# superposition, then fan each one into the positions its codeword row selects.
ZERO_GENERATORS = (4, 5, 6)
ZERO_FANOUT = ((4, 0), (4, 1), (4, 3), (5, 0), (5, 2), (5, 3), (6, 1), (6, 2), (6, 3))


class SteaneLoweringError(PassError):
    """Raised when a module is outside the supported Steane fragment."""


def steane_syndrome_label(bits: tuple[int, ...]) -> str:
    """Select the correction case identified by a three-bit Steane syndrome.

    Case labels are strings because they name entries in ``qstack.select``.
    The all-zero syndrome selects the identity case; every other syndrome
    identifies the physical qubit on which the correction acts.
    """
    fault = _SYNDROME_TABLE[tuple(bits)]
    logger.debug("syndrome: %s, correction: %s", tuple(bits), fault)
    return "none" if fault is None else str(fault)


def steane_decode_bits(bits: tuple[int, ...]) -> int:
    """Recover one logical measurement bit from a seven-bit Steane codeword.

    The decoder locates and flips a possible single-bit measurement error,
    then returns the corrected codeword parity used as the logical outcome.
    """
    if len(bits) != _WIDTH:
        raise ValueError(f"Steane decoding expects {_WIDTH} bits, got {len(bits)}")
    corrected = list(bits)
    syndrome = tuple(sum(corrected[index] for index in support) % 2 for support in _STABILIZER_SUPPORTS)
    fault = _SYNDROME_TABLE[syndrome]
    if fault is not None:
        corrected[fault] ^= 1
    return sum(corrected) % 2


def _register_callbacks(registry: CallbackRegistry) -> None:
    """Install the stateless implementations shared by all generated layers.

    Layer-qualified declarations resolve to these family-level registry keys,
    so repeated lowering adds declarations without duplicating implementations.
    """
    if not registry.has_decoder(_DECODER_IMPLEMENTATION):
        registry.decoder(_DECODER_IMPLEMENTATION)(steane_decode_bits)


class SteaneLowering(StabilizerCodePass):
    """Realize each source qubit as a seven-qubit Steane group.

    The pass prepares encoded zero at each allocation, applies the
    supported logical Cliffords transversally, widens each preparation into
    the encoded state it must prepare, and lowers each logical
    syndrome extraction to measurement and correction. Logical measurement measures every
    qubit in the group and invokes the generated decoder.
    """

    pass_id = "qstack.steane"
    preserve_unhandled_operations = False
    encoding = _STEANE_ENCODING
    family = _FAMILY

    def error(self, context: LoweringContext, message: str) -> PassError:
        return SteaneLoweringError(str(super().error(context, message)))

    def prepare_run(self, module: ModuleOp) -> LoweringContext:
        context = super().prepare_run(module)
        decoder = f"{_FAMILY}.{context.pass_index}:decode"
        context.compiler_callbacks["decoder"] = DecoderOp(decoder, _WIDTH)
        return context

    def operation_handlers(self):
        return {
            HOp: self._lower_one_qubit,
            XOp: self._lower_one_qubit,
            ZOp: self._lower_one_qubit,
            SOp: self._lower_s,
            CxOp: self._lower_cx,
        }

    def prepare_encoded_zero(self, target_value, context):
        """Prepare the seven fresh target qubits as Steane logical zero."""
        group = require_qubit_group(target_value, pass_=self, context=context, description="fresh qubit")
        operations, outputs = _prepare_zero(group.qubits)
        return operations, (QubitGroup(outputs),)

    def _lower_one_qubit(self, source, operands, context):
        """Apply a supported one-qubit Clifford across the group."""
        operations = []
        transformed = []
        group = require_qubit_group(operands[0], pass_=self, context=context, description=source.name)
        for value in group.qubits:
            gate = type(source)(value)
            gate.location = source.location
            operations.append(gate)
            transformed.append(gate.result)
        operations[-1].attributes.update(source.attributes)
        return operations, (QubitGroup(tuple(transformed)),)

    def _lower_s(self, source, operands, context):
        """Apply logical S as S then Z on every qubit of the group.

        S on every qubit acts as S† on the code: logical one is a sum of words of
        weight 3 and 7, which pick up a phase of -i.  Z on every qubit is logical
        Z, and Z S† = S.
        """
        operations = []
        transformed = []
        group = require_qubit_group(operands[0], pass_=self, context=context, description=source.name)
        for value in group.qubits:
            phase = SOp(value)
            flip = ZOp(phase.result)
            for gate in (phase, flip):
                gate.location = source.location
            operations.extend((phase, flip))
            transformed.append(flip.result)
        operations[-1].attributes.update(source.attributes)
        return operations, (QubitGroup(tuple(transformed)),)

    def _lower_cx(self, source, operands, context):
        """Apply pairwise CNOTs across two encoded groups."""
        operations = []
        controls = []
        targets = []
        control_group = require_qubit_group(operands[0], pass_=self, context=context, description="control")
        target_group = require_qubit_group(operands[1], pass_=self, context=context, description="target")
        for control, target_value in zip(control_group.qubits, target_group.qubits, strict=True):
            gate = CxOp(control, target_value)
            gate.location = source.location
            operations.append(gate)
            controls.append(gate.control_out)
            targets.append(gate.target_out)
        operations[-1].attributes.update(source.attributes)
        return operations, (QubitGroup(tuple(controls)), QubitGroup(tuple(targets)))

    def lower_measure(self, source, mapped_operands, context):
        """Measure all seven target qubits and decode one logical result bit."""
        operations = []
        bits = []
        group = require_qubit_group(
            mapped_operands[0],
            pass_=self,
            context=context,
            description="measured qubit",
        )
        for value in group.qubits:
            measure = MeasureOp(operand=value)
            measure.location = source.location
            operations.append(measure)
            bits.append(measure.result)
        decoder = context.compiler_callbacks["decoder"]
        assert isinstance(decoder, DecoderOp)
        decode = DecodeOp(callee=decoder.sym_name.data, bit_operands=bits)
        decode.location = source.location
        decode.attributes.update(source.attributes)
        operations.append(decode)
        return operations, (decode.result,)


def _prepare_zero(
    values: Sequence[SSAValue],
) -> tuple[list[Operation], tuple[SSAValue, ...]]:
    """Build the encoding circuit for logical zero from seven physical zeros.

    Qubits 4, 5, and 6 parameterize the classical generator words in
    superposition.  The CNOT fanout computes those words into the remaining
    positions, producing the Steane logical-zero codeword.  The operations stay
    detached so the kernel driver can record and append the preparation circuit.
    """
    operations = []
    current = list(values)

    # Put the three generator qubits into an equal superposition.
    for index in ZERO_GENERATORS:
        gate = HOp(current[index])
        operations.append(gate)
        current[index] = gate.result

    # Fan each generator bit into the positions selected by its codeword row.
    for control, target in ZERO_FANOUT:
        gate = CxOp(current[control], current[target])
        operations.append(gate)
        current[control], current[target] = gate.control_out, gate.target_out
    return operations, tuple(current)


def lower_steane(result: ModuleOp | CompilationResult, registry: CallbackRegistry) -> CompilationResult:
    """Return a Steane-lowered module and install its callback implementations."""
    lowering = SteaneLowering()
    output = lowering.run(result)
    _register_callbacks(registry)
    lowering.checks.register_callbacks(registry)
    return output
