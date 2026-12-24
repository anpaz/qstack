"""Shared fresh-construction framework for qstack compiler passes."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, TypeAlias, cast

from xdsl.dialects.builtin import ArrayAttr, ModuleOp, StringAttr
from xdsl.ir import Block, Operation, Region, SSAValue

from qstack.compilation import CompilationResult, module_text
from qstack.encoding import Encoding, encoder
from qstack.dialect import QubitType
from qstack.dialect.cliffords import CxOp, HOp, SOp, ZOp
from qstack.dialect.core import (
    AllocOp,
    CallOp,
    DecodeOp,
    DecoderOp,
    KernelOp,
    MeasureOp,
    ReturnOp,
    SelectOp,
    SelectorOp,
    is_preparation,
)

from .checks import (
    PassStructureError,
    check_replacements,
    check_value_pairs,
)

from qstack.passes.contracts import KernelSignature, Qubit, QubitGroup, Replacement
from qstack.validation import PASS_HISTORY_ATTR, validate_module
from qstack.verification.builder import witness_from_replacements
from qstack.verification.verifier import (
    CheckedCompilation,
    VerificationError,
    VerificationReport,
    check_new_step,
)
from qstack.verification.model import RuleKind

logger = logging.getLogger("qstack.passes")

_SOUND = ("VERIFIED", "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS")
_ENCODER_GATES = {"H": HOp, "S": SOp, "Z": ZOp, "CX": CxOp}


def check_step(pass_id: str, step: CompilationResult, started: float) -> CheckedCompilation:
    """Check the step a pass just recorded, and log its verdict and how long it took.

    ``started`` is the :func:`time.perf_counter` reading when the pass began.
    The ``qstack.passes`` logger gets one INFO line per step: the verdict, the
    number of rules, the time to compile the step and the time to check it.
    A refuted step is logged before :class:`VerificationError` propagates.
    """
    compiled = time.perf_counter()
    try:
        checked = check_new_step(step)
    except VerificationError as error:
        _log_step(pass_id, error.report, compiled - started, time.perf_counter() - compiled)
        raise
    assert checked.report is not None
    _log_step(pass_id, checked.report, compiled - started, time.perf_counter() - compiled)
    return checked


def _log_step(pass_id: str, report: VerificationReport, compiling: float, checking: float) -> None:
    detail = "" if report.status in _SOUND else f"  ({report.detail})"
    logger.info(
        "%-34s %-37s %3d rules  compile %6.2fs  verify %6.2fs%s",
        pass_id,
        report.status,
        len(report.rules),
        compiling,
        checking,
        detail,
    )


class PassError(Exception):
    """Raised when a qstack pass cannot transform its input."""


@dataclass
class LoweringContext:
    """Mutable workspace shared while one pass invocation builds its module.

    The engine creates a fresh context for every call to ``LoweringPass.run``.
    ``history`` records the passes already applied to the source module;
    ``pass_index`` derives this invocation's next position from that history.
    ``signatures`` contains the target signature of every source kernel.  A
    pass may add declarations to ``compiler_callbacks``, helper kernels to
    ``helper_kernels``, and private run data to ``data`` while preparing the
    context.

    ``current_kernel`` identifies the kernel currently being lowered so pass
    diagnostics can name it.  The source-to-target value map is intentionally
    local to the kernel builder and is not exposed to handlers through this
    run-wide context.
    """

    history: tuple[str, ...]
    signatures: dict[StringAttr, KernelSignature]
    compiler_callbacks: dict[str, SelectorOp | DecoderOp] = field(default_factory=dict)
    helper_kernels: list[KernelOp] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)
    current_kernel: str | None = None
    replacements: dict[str, tuple[Replacement, ...]] = field(default_factory=dict)

    @property
    def pass_index(self) -> int:
        """Return the one-based history position of the pass being run."""
        return len(self.history) + 1


Lowered: TypeAlias = (
    tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup]]
    | tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup], RuleKind]
    | Operation
)
"""Target operations and outputs, and optionally the kind of rule they apply.

A hook or handler returns the source operation itself for an operation it
leaves as it is: the pass copies it and records the copy as an identity claim.
"""

Handler: TypeAlias = Callable[[Operation, tuple[SSAValue | QubitGroup, ...], LoweringContext], Lowered]


def copy_operation_metadata(source: Operation, target: Operation) -> None:
    """Copy generic attributes, location, and result hints onto a changed operation."""
    target.attributes.update(source.attributes)
    target.location = source.location
    for old_result, new_result in zip(source.results, target.results):
        new_result.name_hint = old_result.name_hint


class LoweringPass:
    """Engine for constructing a new module from operation-level handlers.

    A subclass declares an :class:`Encoding`, registers any generated module
    artifacts in :meth:`prepare_run`, and provides handlers for the operations
    it changes.  The engine derives target signatures, creates new kernel
    blocks, and checks the :class:`Replacement` records returned by
    :meth:`lower_body`.  Operation handlers return target operations and outputs;
    the default body hook supplies their source regions and boundary mappings.
    It never mutates or reuses operations from the source module.

    Each replacement names the rule it applies.  A handler's lowering is a
    ``gate`` rule unless the handler returns another kind as a third element.
    The built-in lowerings name their own: a copy is ``identity``, and under
    an encoding an allocation, a measurement and a preparation are
    ``preparation``, ``measurement`` and ``encoder``, and a call, select or
    return with qubit ports is ``widening``.
    """

    preserve_unhandled_operations = True
    encoding = Encoding.identity()
    pass_id: str | None = None

    def run(self, result: ModuleOp | CompilationResult) -> CheckedCompilation:
        """Transform a module or prior result, record this step and its witness, and check it.

        Returns the step as a :class:`CheckedCompilation`, ``UNSUPPORTED`` when
        no installed rule backend can check it.  A refuted step raises
        :class:`~qstack.verification.VerificationError`.
        """
        started = time.perf_counter()
        if isinstance(result, ModuleOp):
            result = CompilationResult.from_module(result)
        module = result.module
        if result.artifact is not None:
            # The previous step validated and printed the module it returned;
            # the step records the source only if it still prints the same.
            source_snapshot = result.artifact.target
        else:
            validate_module(module)
            source_snapshot = module_text(module)

        context = self.prepare_run(module)

        target_ops: list[Operation] = []
        for op in module.body.ops:
            if isinstance(op, DecoderOp):
                target_ops.append(self._lower_decoder(op, context))
            elif isinstance(op, SelectorOp):
                target_ops.append(self._lower_selector(op, context))
            elif isinstance(op, KernelOp):
                target_ops.append(self._lower_kernel(op, context))
            else:  # pragma: no cover - input verification rejects this
                raise self.error(context, f"unsupported top-level operation {op.name}")
        target_ops.extend(context.compiler_callbacks.values())
        target_ops.extend(context.helper_kernels)

        attributes = dict(module.attributes)
        attributes[PASS_HISTORY_ATTR] = ArrayAttr(
            [
                *(StringAttr(entry) for entry in context.history),
                StringAttr(self.pass_id),
            ]
        )
        output = ModuleOp(
            target_ops,
            attributes=attributes,
            sym_name=module.properties.get("sym_name"),
        )
        output.location = module.location
        validate_module(output)
        build_witness = partial(
            witness_from_replacements, module, output, context.replacements, encoding=self.encoding
        )
        step = CompilationResult.from_step(
            result, output, build_witness, source_snapshot=source_snapshot, validated=True
        )
        return check_step(self.pass_id or type(self).__name__, step, started)

    def prepare_run(self, module: ModuleOp) -> LoweringContext:
        """Analyze the source module and create this invocation's run context."""
        history_attr = module.attributes.get(PASS_HISTORY_ATTR)
        history = (
            () if history_attr is None else tuple(entry.data for entry in cast(ArrayAttr[StringAttr], history_attr))
        )
        signatures = {
            op.sym_name: KernelSignature(
                inputs=self.encoding.map_types(tuple(op.input_types)),
                results=self.encoding.map_types(tuple(op.declared_result_types)),
            )
            for op in module.body.ops
            if isinstance(op, KernelOp)
        }
        return LoweringContext(history, signatures)

    def operation_handlers(self) -> dict[type[Operation], Handler]:
        return {}

    def prepare_encoded_zero(
        self,
        target_value: Qubit | QubitGroup,
        context: LoweringContext,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup]]:
        """Realize logical ``|0>`` in one freshly allocated target representation.

        :meth:`lower_alloc` supplies physical ``|0>`` qubits.  The default is
        therefore sufficient for the identity encoding and encodings whose
        logical zero is the all-zero target state.  Other encodings override
        this hook and return operations and one output representation for the
        prepared logical zero.  The kernel driver records that boundary.
        """
        return [], (target_value,)

    def error(self, context: LoweringContext, message: str) -> PassError:
        where = "" if context.current_kernel is None else f" in kernel @{context.current_kernel}"
        return PassError(f"{type(self).__name__}{where}: {message}")

    def _lower_decoder(
        self,
        source: DecoderOp,
        context: LoweringContext,
    ) -> Operation:
        """Copy an existing decoder declaration into the target module."""
        return source.clone()

    def _lower_selector(
        self,
        source: SelectorOp,
        context: LoweringContext,
    ) -> Operation:
        """Copy an existing selector declaration into the target module."""
        return source.clone()

    def _lower_kernel(self, source: KernelOp, context: LoweringContext) -> KernelOp:
        """Prepare a kernel boundary, obtain body replacements, and assemble them."""
        context.current_kernel = source.sym_name.data
        signature = context.signatures[source.sym_name]
        source_snapshot = source.clone()
        source_operations = tuple(source.body.block.ops)

        # Entry values belong to the new kernel.  The encoding determines which
        # of them jointly represent each borrowed source argument.
        entry_types = self.encoding.map_types(tuple(argument.type for argument in source.body.block.args))
        target_block = Block(arg_types=entry_types)
        entry_values = self._group_values(source.body.block.args, target_block.args, context)
        value_map = dict(self._pair_values(source.body.block.args, entry_values, context))

        replacements = self.lower_body(source_operations, tuple(value_map.items()), context)
        self._check(
            check_replacements,
            context,
            source,
            source_snapshot,
            replacements,
            value_map,
            self.encoding,
        )
        for replacement in replacements:
            self._apply_replacement(replacement, target_block, value_map)
        context.replacements[source.sym_name.data] = tuple(replacements)

        # The body hook does not own the signature.
        target = KernelOp(
            source.sym_name.data,
            input_types=signature.inputs,
            result_types=signature.results,
            region=Region([target_block]),
        )
        target.attributes.update(source.attributes)
        target.location = source.location
        context.current_kernel = None
        return target

    def lower_body(
        self,
        operations: Sequence[Operation],
        inputs: tuple[tuple[SSAValue, SSAValue | QubitGroup], ...],
        context: LoweringContext,
    ) -> list[Replacement]:
        """Describe a body transformation as ordered source/target replacements.

        ``inputs`` pairs source entry values with their prepared target values.
        The default walks the source operations, passes mapped operands to each
        handler, and wraps its returned operations and outputs in a replacement.
        Its local SSA map lets subsequent handlers use earlier target results.

        An override may cover several source operations with one replacement,
        including the entire body, or insert a fragment on live source qubits.
        The returned source fragments must partition ``operations`` in order.
        Target fragments must remain detached and use
        only their mapped boundary inputs or earlier results within the fragment.
        The kernel driver checks and attaches them after this method returns.
        """
        value_map = dict(inputs)
        replacements = []
        for source in operations:
            operands = tuple(value_map[value] for value in source.operands)
            target_operations, outputs, kind = self.lower_operation(source, operands, context)
            replacement = self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)
            replacements.append(replacement)
            value_map.update(replacement.outputs)
        return replacements

    def create_replacement(
        self,
        source: Operation,
        operands: tuple[SSAValue | QubitGroup, ...],
        target_operations: Sequence[Operation],
        outputs: Sequence[SSAValue | QubitGroup],
        context: LoweringContext,
        *,
        kind: RuleKind,
    ) -> Replacement:
        """Record one source operation and its lowering as a replacement.

        ``operands`` are the mapped operands the lowering received, and
        ``target_operations``, ``outputs`` and ``kind`` are what
        ``lower_operation`` returned for them.  The outputs must match the
        source results in number and in the shape the encoding gives them.
        The record is detached: the caller adds its outputs to its value map
        before the next operation, and the kernel driver attaches it after
        checking.
        """
        return Replacement(
            source_operations=(source,),
            target_operations=tuple(target_operations),
            inputs=tuple(dict(zip(source.operands, operands, strict=True)).items()),
            outputs=self._pair_values(source.results, outputs, context),
            kind=kind,
        )

    def _check(
        self,
        check: Callable[..., Any],
        context: LoweringContext,
        *args: Any,
    ) -> Any:
        """Report failed structural checks with the current pass and kernel."""
        try:
            return check(*args)
        except PassStructureError as exc:
            raise self.error(context, str(exc)) from exc

    def _pair_values(
        self,
        source_values: Sequence[SSAValue],
        target_values: Sequence[SSAValue | QubitGroup],
        context: LoweringContext,
    ) -> tuple[tuple[SSAValue, SSAValue | QubitGroup], ...]:
        """Pair source values with target representations of the encoded shape."""
        try:
            pairs = tuple(zip(source_values, target_values, strict=True))
        except ValueError as exc:
            raise self.error(
                context,
                f"handler returned {len(target_values)} outputs for " f"{len(source_values)} source results",
            ) from exc
        self._check(check_value_pairs, context, pairs, self.encoding)
        return pairs

    @staticmethod
    def _apply_replacement(
        replacement: Replacement,
        block: Block,
        value_map: dict[SSAValue, SSAValue | QubitGroup],
    ) -> None:
        """Append a checked target fragment and commit its output correspondence."""
        block.add_ops(replacement.target_operations)
        value_map.update(replacement.outputs)

    def _group_values(
        self,
        source_values: Sequence[SSAValue],
        target_values: Sequence[SSAValue],
        context: LoweringContext,
    ) -> tuple[SSAValue | QubitGroup, ...]:
        """Group flat target IR values according to the source value types."""
        expected_count = len(self.encoding.map_types(tuple(value.type for value in source_values)))
        if len(target_values) != expected_count:
            raise self.error(
                context,
                f"expected {expected_count} target values, got {len(target_values)}",
            )
        grouped: list[SSAValue | QubitGroup] = []
        cursor = 0
        for source_value in source_values:
            if isinstance(source_value.type, QubitType) and not self.encoding.is_identity:
                end = cursor + self.encoding.physical_qubits
                grouped.append(QubitGroup(tuple(target_values[cursor:end])))
                cursor = end
            else:
                grouped.append(target_values[cursor])
                cursor += 1
        return tuple(grouped)

    @staticmethod
    def _flatten(
        values: Sequence[SSAValue | QubitGroup],
    ) -> tuple[SSAValue, ...]:
        return tuple(
            target for value in values for target in (value.qubits if isinstance(value, QubitGroup) else (value,))
        )

    def lower_operation(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup], RuleKind]:
        """Dispatch one source operation and return target operations, outputs and rule kind.

        Outputs follow source result order and may forward mapped inputs even
        when no target operation is needed.  A lowering that returns no kind
        gets the default of its path, as the class docstring lists.  The caller
        passes the result to ``create_replacement`` to record it as a
        Replacement.
        """
        encoded = not self.encoding.is_identity

        def kind(lowered: Lowered, default: RuleKind):
            if lowered is source:
                return self.preserve_operation(source, mapped_operands, context)
            return _with_kind(lowered, default)

        handler = self.operation_handlers().get(type(source))
        if handler is not None:
            return kind(handler(source, mapped_operands, context), "gate")
        if isinstance(source, AllocOp):
            return kind(self.lower_alloc(source, mapped_operands, context), "preparation" if encoded else "identity")
        if isinstance(source, MeasureOp):
            lowered = self.lower_measure(source, mapped_operands, context)
            return kind(lowered, "measurement" if encoded else "identity")
        if isinstance(source, DecodeOp):
            return kind(self.lower_decode(source, mapped_operands, context), "identity")
        if isinstance(source, (CallOp, SelectOp, ReturnOp)):
            lower = {CallOp: self.lower_call, SelectOp: self.lower_select, ReturnOp: self.lower_return}[type(source)]
            return kind(lower(source, mapped_operands, context), "widening" if self._widens(source) else "identity")
        if is_preparation(source) and encoded:
            return kind(self.lower_preparation(source, mapped_operands, context), "encoder")
        if self.preserve_unhandled_operations:
            return self.preserve_operation(source, mapped_operands, context)
        raise self.error(context, f"unsupported operation {source.name!r}")

    def _widens(self, source: Operation) -> bool:
        """Whether the encoding widens a qubit port of ``source``; a callee's new callbacks leave it as it is."""
        ports = (*source.operands, *source.results)
        return not self.encoding.is_identity and any(isinstance(value.type, QubitType) for value in ports)

    def preserve_operation(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup], RuleKind]:
        """Copy an operation the pass leaves as it is onto its mapped operands, as an identity claim.

        This is what a hook or handler that returns its source operation
        gets, and what an unhandled operation gets.  The copy is a new operation of the
        same type with the same attributes and properties; the source
        operation is never attached to the target module.  It is valid only
        when every operand and result is a scalar SSA value in the target
        representation.
        """
        mapper = {operand: value for operand, value in zip(source.operands, mapped_operands, strict=True)}
        target = source.clone_without_regions(mapper)
        return [target], tuple(target.results), "identity"

    def lower_alloc(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup]]:
        """Allocate the target representation of one fresh qubit and prepare ``|0>``.

        One source allocation becomes ``physical_qubits`` target allocations,
        grouped for a non-identity encoding, followed by the operations of
        :meth:`prepare_encoded_zero`.
        """
        allocations = [AllocOp() for _ in range(self.encoding.physical_qubits)]
        for allocation in allocations:
            copy_operation_metadata(source, allocation)
        fresh: SSAValue | QubitGroup = (
            allocations[0].result
            if self.encoding.is_identity
            else QubitGroup(tuple(allocation.result for allocation in allocations))
        )
        operations, outputs = self.prepare_encoded_zero(fresh, context)
        return [*allocations, *operations], tuple(outputs)

    def lower_preparation(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup], RuleKind]:
        """Prepare the state unencoded, then encode each of its qubits with the code's encoder kernel.

        A code lowering builds logical zero, but not an arbitrary state, so it
        keeps the preparation as it is, on unencoded qubits, and calls an
        encoder kernel it adds on each of them.  Each call returns one bundle
        of physical qubits.  This is not fault tolerant: an error on a qubit
        before it is encoded is an error on the logical state.  The
        replacement is a claim of an ``encoder`` rule.
        """
        if source.properties:
            raise self.error(context, f"cannot encode {source.name}: only a preparation without properties is encoded")
        preparation = source.clone_without_regions({})
        copy_operation_metadata(source, preparation)
        kernel = self._encoder_kernel(context)
        operations: list[Operation] = [preparation]
        bundles = []
        for qubit in preparation.results:
            call = CallOp(kernel.sym_name.data, [qubit], [QubitType()] * self.encoding.physical_qubits)
            call.location = source.location
            operations.append(call)
            bundles.append(QubitGroup(tuple(call.results)))
        return operations, tuple(bundles), "encoder"

    def _encoder_kernel(self, context: LoweringContext) -> KernelOp:
        """The kernel that encodes one qubit in the pass's code, added to the module the first time it is used.

        Its body allocates ``n - 1`` qubits and applies the encoder that
        :func:`qstack.encoding.encoder` synthesizes from the code, in
        ``cliffords`` gates, so that it takes ``|psi>`` to ``E|psi>``.
        """
        kernel = context.data.get("encoder_kernel")
        if kernel is not None:
            return kernel
        width = self.encoding.physical_qubits
        block = Block(arg_types=[QubitType()])
        allocations = [AllocOp() for _ in range(width - 1)]
        block.add_ops(allocations)
        wires = [block.args[0], *(allocation.result for allocation in allocations)]
        for gate, targets in encoder(self.encoding):
            op = _ENCODER_GATES[gate](*(wires[target] for target in targets))
            block.add_op(op)
            for target, result in zip(targets, op.results, strict=True):
                wires[target] = result
        block.add_op(ReturnOp(operands=wires))
        kernel = KernelOp(
            f"__qstack_encode_{context.pass_index}",
            input_types=[QubitType()],
            result_types=[QubitType()] * width,
            region=Region([block]),
        )
        context.data["encoder_kernel"] = kernel
        context.helper_kernels.append(kernel)
        return kernel

    def lower_measure(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> Lowered:
        if self.encoding.is_identity:
            return source
        target = MeasureOp(operand=mapped_operands[0])
        copy_operation_metadata(source, target)
        return [target], (target.result,)

    def lower_decode(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> Lowered:
        """Leave a decode as it is: its operands are bits, which no encoding widens."""
        return source

    def lower_call(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> Lowered:
        assert isinstance(source, CallOp)
        if not self._widens(source):
            return source
        callee_signature = context.signatures[source.callee.root_reference]
        target = CallOp(
            source.callee,
            self._flatten(mapped_operands),
            callee_signature.results,
        )
        copy_operation_metadata(source, target)
        return [target], self._group_values(source.results, target.results, context)

    def lower_select(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> Lowered:
        assert isinstance(source, SelectOp)
        if not self._widens(source):
            return source
        bit_count = len(source.bit_operands)
        bits = mapped_operands[:bit_count]
        arguments = mapped_operands[bit_count:]
        result_types = self.encoding.map_types(tuple(result.type for result in source.results))
        target = SelectOp(
            callee=source.callee,
            bit_operands=bits,
            cases=dict(source.cases.data),
            case_arguments=self._flatten(arguments),
            result_types=result_types,
        )
        copy_operation_metadata(source, target)
        return [target], self._group_values(source.results, target.results, context)

    def lower_return(
        self,
        source: Operation,
        mapped_operands: tuple[SSAValue | QubitGroup, ...],
        context: LoweringContext,
    ) -> Lowered:
        if not self._widens(source):
            return source
        target = ReturnOp(operands=self._flatten(mapped_operands))
        copy_operation_metadata(source, target)
        return [target], ()


class OptimizationPass(LoweringPass):
    """Base for fragment replacements that preserve the representation of values.

    Optimizations use the same construction contract as lowerings.  They may
    override ``lower_body`` to replace several source operations at a time,
    returning explicit source/target regions and their boundary correspondence.
    The identity encoding keeps qubits and bits scalar on both sides.
    """


def _with_kind(
    lowered: Lowered, default: RuleKind
) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup], RuleKind]:
    """Give a lowering that names no rule kind the default of its path."""
    if len(lowered) == 3:
        return lowered
    operations, outputs = lowered
    return operations, outputs, default


def require_qubit_group(
    value: Qubit | QubitGroup,
    *,
    pass_: LoweringPass,
    context: LoweringContext,
    description: str,
) -> QubitGroup:
    """Return an encoded qubit operand or raise a pass-local diagnostic."""
    if not isinstance(value, QubitGroup):
        raise pass_.error(context, f"expected a qubit group for {description}")
    return value
