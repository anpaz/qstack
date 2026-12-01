"""What passes into a CSS stabilizer code share.

``StabilizerChecks`` describes a code's checks, read from its encoding, and
builds its syndrome circuits, correction kernels and selectors.
``StabilizerCodePass`` is the parent of the code passes: it turns each logical
syndrome extraction into the claims ``StabilizerChecks`` makes for it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import ClassVar

from xdsl.dialects.builtin import ModuleOp, SymbolRefAttr
from xdsl.ir import Block, Operation, Region, SSAValue

from qstack.dialect import BitType, QubitType
from qstack.dialect.cliffords import CxOp, HOp, XOp, ZOp
from qstack.dialect.core import (
    AllocOp,
    CallOp,
    KernelOp,
    MeasureOp,
    ReturnOp,
    SelectOp,
    SelectorOp,
)
from qstack.dialect.qec import SyndromeExtractionOp
from qstack.encoding import Encoding
from qstack.passes.base import LoweringContext, LoweringPass, require_qubit_group
from qstack.passes.contracts import QubitGroup, Replacement
from qstack.runtime.registry import CallbackRegistry
from qstack.verification.model import CaseTag


@dataclass(frozen=True)
class _SyndromeRound:
    """The helpers of one kind of check: its syndrome kernel, selector and corrections.

    ``corrections[i]`` applies ``pauli`` to qubit ``i``, so it fixes that error.
    """

    kernel: str
    selector: str
    arity: int
    corrections: tuple[str, ...]
    pauli: str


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
    """Build syndrome circuits, correction kernels and selectors for a CSS code.

    ``width`` is the number of physical qubits in a code block.  ``z_checks``
    are the supports of the code's Z checks, which detect bit flips and are
    corrected with X.  ``x_checks`` are the supports of its X checks, which
    detect phase flips and are corrected with Z.  A code may have only one
    kind; a self-dual code such as Steane's has the same supports for both.
    Each kind has its own syndrome kernel, corrections and selector.
    """

    family: str
    width: int
    z_checks: tuple[tuple[int, ...], ...] = ()
    x_checks: tuple[tuple[int, ...], ...] = ()

    @classmethod
    def from_encoding(cls, family: str, encoding: Encoding) -> StabilizerChecks:
        """Read a code's checks from its encoding's stabilizers, keeping their order.

        A word with only Z and I is a Z check, and a word with only X and I is
        an X check, each on the qubits where it is not I.  Any other word, or a
        minus sign, is not a check this class can build, so it raises
        ``ValueError``.
        """
        checks: dict[str, list[tuple[int, ...]]] = {"Z": [], "X": []}
        for word in encoding.stabilizers:
            sign, letters = word[0], word[1:]
            kinds = set(letters) - {"I"}
            if sign != "+" or len(kinds) != 1 or not kinds <= {"X", "Z"}:
                raise ValueError(f"stabilizer {word} is not a CSS check with a + sign")
            (kind,) = kinds
            checks[kind].append(tuple(index for index, letter in enumerate(letters) if letter == kind))
        return cls(family, encoding.physical_qubits, tuple(checks["Z"]), tuple(checks["X"]))

    def _kinds(self) -> tuple[tuple[str, tuple[tuple[int, ...], ...], bool], ...]:
        """Return each kind of check the code has as ``(basis, supports, phase)``, Z checks first."""
        kinds = (("bit", self.z_checks, False), ("phase", self.x_checks, True))
        return tuple(kind for kind in kinds if kind[1])

    def prepare(self, module: ModuleOp, context: LoweringContext) -> None:
        """Add the helper kernels and selectors once, if the module extracts syndromes."""
        if not any(isinstance(op, SyndromeExtractionOp) for op in module.walk()):
            return
        width = self.width

        source = f"{self.family}.{context.pass_index}"
        stem = f"__qstack_{self.family}_{context.pass_index}"
        identity = f"{stem}_identity"
        context.helper_kernels.append(_correction_kernel(identity, width))
        context.data["syndrome_identity"] = identity

        rounds = []
        for basis, supports, phase in self._kinds():
            kernel = f"{stem}_{basis}_syndrome"
            selector = SelectorOp(f"{source}:{basis}_syndrome", len(supports))
            context.compiler_callbacks[f"{basis}_syndrome"] = selector
            context.helper_kernels.append(_syndrome_kernel(kernel, width, supports, phase=phase))
            gate = ZOp if phase else XOp
            corrections = tuple(f"{stem}_correct_{'z' if phase else 'x'}_{index}" for index in range(width))
            context.helper_kernels.extend(
                _correction_kernel(name, width, gate, index) for index, name in enumerate(corrections)
            )
            rounds.append(_SyndromeRound(kernel, selector.sym_name.data, len(supports), corrections, _PAULIS[gate]))
        context.data["syndrome_rounds"] = tuple(rounds)

    def claims(self, source: SyndromeExtractionOp, group: QubitGroup, context: LoweringContext) -> list[Replacement]:
        """Return the claims that implement one extraction, a round per kind of check.

        Each round measures one kind of check and applies the correction the
        syndrome selects.  Each claim tags each correction case with the error
        it fixes; the identity case is the default.  A code with one kind of
        check replaces the extraction with its round.  A code with both kinds
        replaces the extraction with the identity and inserts each round after
        it as a claim against the identity, so each claim has one ``select``.
        A round's syndrome bits go only to its own ``select``, so no bit leaves
        its claim.
        """
        data = group.qubits
        data_types = [QubitType()] * len(data)
        rounds = []
        last = None
        for round_ in context.data["syndrome_rounds"]:
            extract = CallOp(round_.kernel, data, [BitType()] * round_.arity + data_types)
            cases = {"none": SymbolRefAttr(context.data["syndrome_identity"])}
            cases.update({str(index): SymbolRefAttr(name) for index, name in enumerate(round_.corrections)})
            last = SelectOp(
                callee=round_.selector,
                bit_operands=extract.results[: round_.arity],
                cases=cases,
                case_arguments=extract.results[round_.arity :],
                result_types=data_types,
            )
            # The identity case is the default; each correction case undoes one error.
            tags = tuple(CaseTag(str(index), fixes=(index, round_.pauli)) for index in range(len(round_.corrections)))
            extract.location = last.location = source.location
            data = tuple(last.results)
            rounds.append((extract, last, tags))
        if last is not None:
            # As in other lowerings, the operation that produces the final
            # representation carries the source operation's attributes.
            last.attributes.update(source.attributes)
        (value,), (result,) = source.operands, source.results
        if len(rounds) == 1:
            ((extract, select, tags),) = rounds
            outputs = ((result, QubitGroup(tuple(select.results))),)
            return [Replacement((source,), (extract, select), ((value, group),), outputs, tags, kind="fixup")]
        # The extraction's matrix is the identity, so the empty target is a gate rule.
        claims = [Replacement((source,), (), ((value, group),), ((result, group),), kind="gate")]
        for extract, select, tags in rounds:
            outputs = ((result, QubitGroup(tuple(select.results))),)
            claims.append(Replacement((), (extract, select), claims[-1].outputs, outputs, tags, kind="fixup"))
        return claims

    def register_callbacks(self, registry: CallbackRegistry) -> None:
        """Install a stateless selector per kind of check, mapping a syndrome to its correction case."""
        for basis, supports, _ in self._kinds():
            implementation = f"{self.family}:{basis}_syndrome"
            if not registry.has_selector(implementation):
                registry.selector(implementation)(_correction_selector(syndrome_table(supports, self.width)))


class StabilizerCodePass(LoweringPass):
    """A pass into a stabilizer code whose syndrome extractions make their own claims.

    A subclass declares its ``encoding`` and ``family``, and its ``checks``
    are read from the encoding.  Every operation but
    ``qec.syndrome_extraction`` goes to the pass's handlers and becomes one
    claim.  Each extraction becomes the claims ``checks`` makes for it, so a
    code with both kinds of check gets one claim per round.
    """

    family: ClassVar[str]
    """The prefix of the pass's callbacks and helper kernels, as in ``steane.2:bit_syndrome``."""

    @cached_property
    def checks(self) -> StabilizerChecks:
        """The code's checks, read from the pass's encoding."""
        return StabilizerChecks.from_encoding(self.family, self.encoding)

    def prepare_run(self, module: ModuleOp) -> LoweringContext:
        """Add the helper kernels and selectors that the module's syndrome extractions use."""
        context = super().prepare_run(module)
        self.checks.prepare(module, context)
        return context

    def lower_body(
        self,
        operations: Sequence[Operation],
        inputs: tuple[tuple[SSAValue, SSAValue | QubitGroup], ...],
        context: LoweringContext,
    ) -> list[Replacement]:
        value_map = dict(inputs)
        replacements = []
        for source in operations:
            operands = tuple(value_map[value] for value in source.operands)
            if isinstance(source, SyndromeExtractionOp):
                group = require_qubit_group(operands[0], pass_=self, context=context, description=source.name)
                claims = self.checks.claims(source, group, context)
            else:
                target_operations, outputs, kind = self.lower_operation(source, operands, context)
                claims = [self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)]
            for claim in claims:
                replacements.append(claim)
                value_map.update(claim.outputs)
        return replacements


def _correction_selector(table: dict[tuple[int, ...], int | None]):
    """Return a selector that maps each syndrome in ``table`` to its correction case."""

    def select_correction(bits: tuple[int, ...]) -> str:
        fault = table[bits]
        return "none" if fault is None else str(fault)

    return select_correction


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


def _correction_kernel(name: str, width: int, gate_type=None, index: int | None = None) -> KernelOp:
    """Build a case kernel that applies ``gate_type`` on qubit ``index``, or nothing.

    A Pauli is its own inverse, so the kernel fixes that same Pauli on that
    qubit; the claim's tag for the select's case says so.
    """
    qubit_types = [QubitType()] * width
    block = Block(arg_types=qubit_types)
    data = list(block.args)
    if gate_type is not None:
        assert index is not None
        gate = gate_type(data[index])
        block.add_op(gate)
        data[index] = gate.result
    block.add_op(ReturnOp(operands=data))
    return KernelOp(name, input_types=qubit_types, result_types=qubit_types, region=Region([block]))


_PAULIS = {XOp: "X", ZOp: "Z"}
