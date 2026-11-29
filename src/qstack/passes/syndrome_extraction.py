"""Lower logical syndrome extraction for CSS codes using parity-check circuits."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from xdsl.dialects.builtin import ModuleOp, SymbolRefAttr
from xdsl.ir import Block, Operation, Region, SSAValue

from qstack.dialect import BitType, QubitType
from qstack.dialect.cliffords import CxOp, HOp, XOp, ZOp
from qstack.dialect.core import AllocOp, CallOp, KernelOp, MeasureOp, ReturnOp, SelectOp, SelectorOp
from qstack.dialect.qec import SyndromeExtractionOp
from qstack.passes.contracts import QubitGroup
from qstack.runtime.registry import CallbackRegistry

if TYPE_CHECKING:
    from qstack.passes.base import LoweringContext


@dataclass(frozen=True)
class _SyndromeRound:
    kernel: str
    corrections: tuple[str, ...]


def syndrome_table(supports: Sequence[Sequence[int]], width: int) -> dict[tuple[int, ...], int | None]:
    """Map each single-qubit fault's parity-check column to its position."""
    return {
        (0,) * len(supports): None,
        **{tuple(int(index in support) for support in supports): index for index in range(width)},
    }


@dataclass(frozen=True)
class StabilizerChecks:
    """Build syndrome circuits, correction kernels and the selector for X or Z parity checks.

    Each ``phase_rounds`` entry is one round of a logical extraction: ``False``
    measures Z checks and corrects with X, ``True`` measures X checks and
    corrects with Z.
    """

    family: str
    supports: tuple[tuple[int, ...], ...]
    phase_rounds: tuple[bool, ...]

    def prepare(self, module: ModuleOp, context: LoweringContext, width: int) -> None:
        """Add the helper kernels and selector once, if the module extracts syndromes."""
        if not any(isinstance(op, SyndromeExtractionOp) for op in module.walk()):
            return

        source = f"{self.family}.{context.pass_index}"
        stem = f"__qstack_{self.family}_{context.pass_index}"
        identity = f"{stem}_identity"
        context.helper_kernels.append(_correction_kernel(identity, width))
        context.data["syndrome_identity"] = identity
        context.compiler_callbacks["syndrome"] = SelectorOp(f"{source}:syndrome", len(self.supports))

        rounds = []
        for phase in self.phase_rounds:
            basis = "phase" if phase else "bit"
            kernel = f"{stem}_{basis}_syndrome"
            context.helper_kernels.append(_syndrome_kernel(kernel, width, self.supports, phase=phase))
            gate = ZOp if phase else XOp
            corrections = tuple(f"{stem}_correct_{'z' if phase else 'x'}_{index}" for index in range(width))
            context.helper_kernels.extend(
                _correction_kernel(name, width, gate, index) for index, name in enumerate(corrections)
            )
            rounds.append(_SyndromeRound(kernel, corrections))
        context.data["syndrome_rounds"] = tuple(rounds)

    def lower(
        self, source: SyndromeExtractionOp, group: QubitGroup, context: LoweringContext,
    ) -> tuple[list[Operation], tuple[QubitGroup]]:
        """Measure each round's syndrome and apply the correction it selects.

        The syndrome bits of a round go only to that round's ``select``, so no
        bit leaves the fragment.
        """
        data = group.qubits
        data_types = [QubitType()] * len(data)
        arity = len(self.supports)
        selector = context.compiler_callbacks["syndrome"]
        assert isinstance(selector, SelectorOp)
        operations: list[Operation] = []
        for round_ in context.data["syndrome_rounds"]:
            extract = CallOp(round_.kernel, data, [BitType()] * arity + data_types)
            cases = {"none": SymbolRefAttr(context.data["syndrome_identity"])}
            cases.update({str(index): SymbolRefAttr(name) for index, name in enumerate(round_.corrections)})
            select = SelectOp(
                callee=selector.sym_name.data, bit_operands=extract.results[:arity],
                cases=cases, case_arguments=extract.results[arity:], result_types=data_types,
            )
            extract.location = select.location = source.location
            operations.extend((extract, select))
            data = tuple(select.results)
        operations[-1].attributes.update(source.attributes)
        return operations, (QubitGroup(data),)

    def register_callbacks(self, registry: CallbackRegistry, width: int) -> None:
        """Install the stateless selector that maps a syndrome to its correction case."""
        implementation = f"{self.family}:syndrome"
        if not registry.has_selector(implementation):
            table = syndrome_table(self.supports, width)

            @registry.selector(implementation)
            def select_correction(bits: tuple[int, ...]) -> str:
                fault = table[bits]
                return "none" if fault is None else str(fault)


def _syndrome_kernel(
    name: str, width: int, supports: Sequence[Sequence[int]], *, phase: bool,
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
        name, input_types=qubit_types, result_types=[BitType()] * len(supports) + qubit_types,
        region=Region([block]),
    )


def _correction_kernel(name: str, width: int, gate_type=None, index: int | None = None) -> KernelOp:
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
