"""What passes into a CSS stabilizer code share.

``StabilizerChecks`` describes a code's checks, read from its encoding, and
builds the circuits that measure them and the fixups that follow: one helper
kernel per check, which measures it, and one per check that applies its
destabilizer, a Pauli that flips that check and no other and leaves the
logical state alone.  ``StabilizerCodePass`` is the parent of the code
passes: it turns each logical syndrome extraction into one fixup claim per
check, tags the cases of every select it introduces, and states what each
measurement's decoder returns.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from typing import ClassVar

from xdsl.dialects.builtin import ModuleOp, SymbolRefAttr
from xdsl.ir import Block, Operation, Region, SSAValue

from qstack.dialect import BitType, QubitType
from qstack.dialect.cliffords import CxOp, HOp, XOp, YOp, ZOp
from qstack.dialect.core import (
    AllocOp,
    CallOp,
    DecodeOp,
    KernelOp,
    MeasureOp,
    ReturnOp,
    SelectOp,
    SelectorOp,
    UnitaryGateOp,
)
from qstack.dialect.qec import SyndromeExtractionOp
from qstack.encoding import Encoding, destabilizers, readout_premise
from qstack.passes.base import LoweringContext, LoweringPass, require_qubit_group
from qstack.passes.contracts import FIXUP_CASES, QubitGroup, Replacement, fixup_case, fixup_tags
from qstack.runtime.registry import CallbackRegistry
from qstack.verification.model import CaseTag, DecoderPremise


def syndrome_table(supports: Sequence[Sequence[int]], width: int) -> dict[tuple[int, ...], int | None]:
    """Map each single-qubit fault's parity-check column to its position.

    The table identifies a single fault only if every column is nonzero and
    no two columns are equal, so any other set of checks raises ``ValueError``.
    """
    table: dict[tuple[int, ...], int | None] = {(0,) * len(supports): None}
    for index in range(width):
        column = tuple(int(index in support) for support in supports)
        if column in table:
            other = table[column]
            clash = "no fault" if other is None else f"qubit {other}"
            raise ValueError(f"qubit {index} has the same syndrome as {clash}")
        table[column] = index
    return table


@dataclass(frozen=True)
class StabilizerChecks:
    """Build check circuits, destabilizer kernels and the fixup selector for a CSS code.

    ``width`` is the number of physical qubits in a code block.  ``z_checks``
    are the supports of the code's Z checks and ``x_checks`` those of its X
    checks; a code may have only one kind.  ``destabilizers`` holds, for each
    check, Z checks first, the Pauli word that fixes it.
    """

    family: str
    width: int
    z_checks: tuple[tuple[int, ...], ...] = ()
    x_checks: tuple[tuple[int, ...], ...] = ()
    destabilizers: tuple[str, ...] = ()

    @classmethod
    def from_encoding(cls, family: str, encoding: Encoding) -> StabilizerChecks:
        """Read a code's checks from its encoding's stabilizers, keeping their order.

        A word with only Z and I is a Z check, and a word with only X and I is
        an X check, each on the qubits where it is not I.  Any other word, or a
        minus sign, is not a check this class can build, so it raises
        ``ValueError``.  Each check's destabilizer comes from the encoding.
        """
        kinds = []
        for word in encoding.stabilizers:
            sign, letters = word[0], word[1:]
            kind = set(letters) - {"I"}
            if sign != "+" or len(kind) != 1 or not kind <= {"X", "Z"}:
                raise ValueError(f"stabilizer {word} is not a CSS check with a + sign")
            kinds.append(kind.pop())
        checks: dict[str, list[tuple[tuple[int, ...], str]]] = {"Z": [], "X": []}
        for word, kind, fix in zip(encoding.stabilizers, kinds, destabilizers(encoding), strict=True):
            checks[kind].append((tuple(index for index, letter in enumerate(word[1:]) if letter == kind), fix))
        ordered = (*checks["Z"], *checks["X"])
        return cls(
            family,
            encoding.physical_qubits,
            tuple(support for support, _ in checks["Z"]),
            tuple(support for support, _ in checks["X"]),
            tuple(fix for _, fix in ordered),
        )

    def _checks(self) -> tuple[tuple[tuple[int, ...], bool], ...]:
        """Each check as ``(support, phase)``, Z checks first; ``phase`` marks an X check."""
        return (*((support, False) for support in self.z_checks), *((support, True) for support in self.x_checks))

    def prepare(self, module: ModuleOp, context: LoweringContext, *, preparation: bool = False) -> None:
        """Declare the selector once, if the module needs check measurements.

        A module needs them if it extracts syndromes or, when ``preparation``
        is set because the pass prepares logical zero by measuring checks, if
        it allocates.  The helper kernels of a check are added the first time
        a round measures it, so the module gains no kernel it never calls.
        """
        uses = (SyndromeExtractionOp, AllocOp) if preparation else (SyndromeExtractionOp,)
        if not any(isinstance(op, uses) for op in module.walk()):
            return
        selector = SelectorOp(f"{self.family}.{context.pass_index}:fix_check", 1)
        context.compiler_callbacks["fix_check"] = selector
        context.data["check_kernels"] = {}

    def _kernels(self, context: LoweringContext, index: int) -> tuple[str, str, str]:
        """The names of the identity, check ``index``'s measurement and its destabilizer, added on first use."""
        stem = f"__qstack_{self.family}_{context.pass_index}"
        added = context.data["check_kernels"]
        names = (f"{stem}_identity", f"{stem}_check_{index}", f"{stem}_fix_{index}")
        if names[0] not in added:
            added[names[0]] = _pauli_kernel(names[0], "+" + "I" * self.width)
            context.helper_kernels.append(added[names[0]])
        if names[1] not in added:
            support, phase = self._checks()[index]
            added[names[1]] = _syndrome_kernel(names[1], self.width, (support,), phase=phase)
            added[names[2]] = _pauli_kernel(names[2], self.destabilizers[index])
            context.helper_kernels.extend((added[names[1]], added[names[2]]))
        return names

    def round(
        self, data: Sequence[SSAValue], context: LoweringContext, checks: Sequence[int]
    ) -> tuple[list[Operation], tuple[SSAValue, ...]]:
        """Measure each of ``checks`` in turn and, if it gives 1, apply its destabilizer.

        Each check is a call to its helper kernel followed by a one-bit select
        of the identity or its destabilizer.  Returns the operations and the
        data qubits after them.
        """
        operations: list[Operation] = []
        types = [QubitType()] * self.width
        selector = context.compiler_callbacks["fix_check"]
        assert isinstance(selector, SelectorOp)
        for index in checks:
            identity, measure, flip = self._kernels(context, index)
            call = CallOp(measure, data, [BitType(), *types])
            select = SelectOp(
                callee=selector.sym_name.data,
                bit_operands=call.results[:1],
                cases=dict(zip(FIXUP_CASES, (SymbolRefAttr(identity), SymbolRefAttr(flip)))),
                case_arguments=call.results[1:],
                result_types=types,
            )
            operations.extend((call, select))
            data = tuple(select.results)
        return operations, tuple(data)

    def claims(self, source: SyndromeExtractionOp, group: QubitGroup, context: LoweringContext) -> list[Replacement]:
        """Return the claims that implement one extraction: the identity, then one fixup per check.

        The extraction's matrix is the identity, so its claim is a gate rule
        with an empty target.  Each check is then inserted as a fixup claim
        against the identity, which measures the check and applies its
        destabilizer if it gives 1.  In the code space every check gives 0.

        The fixup claims come tagged, and the last check's fixup carries the
        source operation's attributes.
        """
        (value,), (result,) = source.operands, source.results
        selector = context.compiler_callbacks["fix_check"].sym_name.data
        last = len(self.destabilizers) - 1
        claims = [Replacement((source,), (), ((value, group),), ((result, group),), kind="gate")]
        for index in range(len(self.destabilizers)):
            operations, data = self.round(claims[-1].outputs[0][1].qubits, context, (index,))
            for op in operations:
                op.location = source.location
            if index == last:
                # As in other lowerings, the operation that produces the final
                # representation carries the source operation's attributes.
                operations[-1].attributes.update(source.attributes)
            outputs = ((result, QubitGroup(data)),)
            claims.append(
                Replacement(
                    (),
                    tuple(operations),
                    claims[-1].outputs,
                    outputs,
                    check_tags(operations, selector),
                    kind="fixup",
                )
            )
        return claims

    def register_callbacks(self, registry: CallbackRegistry) -> None:
        """Install the stateless selector that returns a check's bit as the case to run."""
        implementation = f"{self.family}:fix_check"
        if not registry.has_selector(implementation):
            registry.selector(implementation)(_fix_check)


def _fix_check(bits: tuple[int, ...]) -> str:
    """Run case ``fixup``, the destabilizer, when the check gives 1, and case ``done`` otherwise."""
    (bit,) = bits
    return fixup_case(bit)


def check_tags(operations: Sequence[Operation], selector: str) -> tuple[CaseTag, ...]:
    """Tag the cases of every select of ``selector`` among ``operations``: ``done`` on 0, ``fixup`` on 1.

    A select is named by its position among the selects of ``operations``.
    """
    selects = [op for op in operations if isinstance(op, SelectOp)]
    return tuple(
        tag
        for index, op in enumerate(selects)
        if op.callee.root_reference.data == selector
        for tag in fixup_tags(index)
    )


class StabilizerCodePass(LoweringPass):
    """A pass into a stabilizer code whose syndrome extractions make their own claims.

    A subclass declares its ``encoding`` and ``family``, and its ``checks``
    are read from the encoding.  Every operation but
    ``qec.syndrome_extraction`` goes to the pass's handlers and becomes one
    claim.  Each extraction becomes the claims ``checks`` makes for it.  The
    pass tags the cases of every select of its check selector, and states
    what the decoder of each measurement returns.
    """

    family: ClassVar[str]
    """The prefix of the pass's callbacks and helper kernels, as in ``steane.2:fix_check``."""

    prepares_by_projection: ClassVar[bool] = False
    """Whether the pass prepares logical zero by measuring checks, so allocations need the check kernels."""

    @cached_property
    def checks(self) -> StabilizerChecks:
        """The code's checks, read from the pass's encoding."""
        return StabilizerChecks.from_encoding(self.family, self.encoding)

    def prepare_run(self, module: ModuleOp) -> LoweringContext:
        """Add the helper kernels and the selector that the module's checks use."""
        context = super().prepare_run(module)
        self.checks.prepare(module, context, preparation=self.prepares_by_projection)
        return context

    def lower_body(
        self,
        operations: Sequence[Operation],
        inputs: tuple[tuple[SSAValue, SSAValue | QubitGroup], ...],
        context: LoweringContext,
    ) -> list[Replacement]:
        value_map = dict(inputs)
        replacements = []
        selector = context.compiler_callbacks.get("fix_check")
        for source in operations:
            operands = tuple(value_map[value] for value in source.operands)
            if isinstance(source, SyndromeExtractionOp):
                group = require_qubit_group(operands[0], pass_=self, context=context, description=source.name)
                claims = self.checks.claims(source, group, context)
            else:
                target_operations, outputs, kind = self.lower_operation(source, operands, context)
                claims = [self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)]
                if isinstance(source, MeasureOp):
                    group = require_qubit_group(operands[0], pass_=self, context=context, description=source.name)
                    try:
                        premise = self.decoder_premise(group, target_operations)
                    except ValueError as exc:
                        raise self.error(context, f"cannot state what the decoder returns: {exc}") from exc
                    claims = [replace(claims[0], decoder_premise=premise)]
                if selector is not None:
                    claims = [
                        replace(claim, case_tags=check_tags(claim.target_operations, selector.sym_name.data))
                        for claim in claims
                    ]
            for claim in claims:
                replacements.append(claim)
                value_map.update(claim.outputs)
        return replacements

    def decoder_premise(self, group: QubitGroup, operations: Sequence[Operation]) -> DecoderPremise:
        """State what the decoder of a measurement's target returns, from the encoding and the target's gates.

        The words are over the decoder's bits, so a letter of a word sits on
        the wire whose measurement gives that bit.  Raises ``ValueError`` when
        the target's measurements cannot read logical Z.
        """
        wires = {value: index for index, value in enumerate(group.qubits)}
        gates = []
        measured: dict[SSAValue, int] = {}
        bits: list[int] = []
        for op in operations:
            if isinstance(op, UnitaryGateOp):
                positions = tuple(wires[value] for value in op.operands)
                gates.append((op.unitary(), positions))
                wires.update(zip(op.results, positions, strict=True))
            elif isinstance(op, MeasureOp):
                measured[op.result] = wires[op.qubit]
            elif isinstance(op, DecodeOp):
                bits = [measured[bit] for bit in op.bit_operands]
        logical_z, stabilizers = readout_premise(self.encoding, gates)

        def over_bits(word: str) -> str:
            return word[0] + "".join(word[1 + wire] for wire in bits)

        return DecoderPremise(over_bits(logical_z), tuple(over_bits(word) for word in stabilizers))


def _syndrome_kernel(
    name: str,
    width: int,
    supports: Sequence[Sequence[int]],
    *,
    phase: bool,
) -> KernelOp:
    """Measure Z or X parity checks and return the syndrome followed by the data."""
    qubit_types = [QubitType()] * width
    block = Block(arg_types=qubit_types)
    allocations = [AllocOp() for _ in supports]
    block.add_ops(allocations)
    ancillas = [allocation.result for allocation in allocations]
    data = list(block.args)

    for index, support in enumerate(supports):
        if phase:
            h = HOp(ancillas[index])
            block.add_op(h)
            ancillas[index] = h.result
        for position in support:
            if phase:
                gate = CxOp(ancillas[index], data[position])
                ancillas[index], data[position] = gate.control_out, gate.target_out
            else:
                gate = CxOp(data[position], ancillas[index])
                data[position], ancillas[index] = gate.control_out, gate.target_out
            block.add_op(gate)
        if phase:
            h = HOp(ancillas[index])
            block.add_op(h)
            ancillas[index] = h.result

    measurements = [MeasureOp(operand=ancilla) for ancilla in ancillas]
    block.add_ops(measurements)
    block.add_op(ReturnOp(operands=[*(measure.result for measure in measurements), *data]))
    return KernelOp(
        name,
        input_types=qubit_types,
        result_types=[BitType()] * len(supports) + qubit_types,
        region=Region([block]),
    )


def _pauli_kernel(name: str, word: str) -> KernelOp:
    """Build a case kernel that applies the Pauli ``word`` to its qubits, one gate per letter that is not I."""
    letters = word[1:]
    qubit_types = [QubitType()] * len(letters)
    block = Block(arg_types=qubit_types)
    data = list(block.args)
    for index, letter in enumerate(letters):
        if letter != "I":
            gate = _GATES[letter](data[index])
            block.add_op(gate)
            data[index] = gate.result
    block.add_op(ReturnOp(operands=data))
    return KernelOp(name, input_types=qubit_types, result_types=qubit_types, region=Region([block]))


_GATES = {"X": XOp, "Y": YOp, "Z": ZOp}
