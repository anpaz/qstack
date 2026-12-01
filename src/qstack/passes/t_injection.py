"""Replace each T gate with magic-state injection.

A T gate is applied with Clifford operations and one magic state.  The pass
prepares ``T|+>`` on a fresh qubit, entangles it with the target qubit, and
measures it.  Outcome 0 leaves ``T`` applied to the qubit and outcome 1 leaves
``T†``, which an S gate turns into ``T``, since ``S T† = T``.  A fresh selector
picks the correction from the outcome:

.. code-block:: text

    %a = magic.t_state
    %c, %d = cliffords.cx %q, %a
    %m = qstack.measure %d
    %r = qstack.select @t_injection.1:correction(%m) [%c] {"0" = @identity, "1" = @s}

Each injection is one fixup claim.  Its rule tags case ``"0"`` with bit 0
being 0 and case ``"1"`` with bit 0 being 1, so the verifier checks each case
on its own branch and never needs to know what the selector does.  The output
has no T gates: its non-Clifford content is the magic states.
"""

from __future__ import annotations

from collections.abc import Sequence

from xdsl.dialects.builtin import ModuleOp, SymbolRefAttr
from xdsl.ir import Block, Operation, Region, SSAValue

from qstack.compilation import CompilationResult
from qstack.dialect import QubitType
from qstack.dialect.cliffords import CxOp, SOp
from qstack.dialect.core import KernelOp, MeasureOp, ReturnOp, SelectOp, SelectorOp
from qstack.dialect.magic import TOp, TStateOp
from qstack.passes.base import LoweringContext, LoweringPass, copy_operation_metadata
from qstack.passes.contracts import QubitGroup, Replacement
from qstack.runtime.registry import CallbackRegistry
from qstack.verification.model import CaseTag

_FAMILY = "t_injection"
_IMPLEMENTATION = f"{_FAMILY}:correction"

# Each case assumes the value of the select's only bit on its branch.
_CASE_TAGS = (CaseTag("0", outcomes=((0, 0),)), CaseTag("1", outcomes=((0, 1),)))


def _correction(bits: tuple[int, ...]) -> str:
    """Return the case for the measured outcome: no correction on 0, S on 1."""
    (bit,) = bits
    return str(bit)


def _register_callbacks(registry: CallbackRegistry) -> None:
    """Install the stateless selector shared by every layer of the pass."""
    if not registry.has_selector(_IMPLEMENTATION):
        registry.selector(_IMPLEMENTATION)(_correction)


def _case_kernel(name: str, gate: type[SOp] | None) -> KernelOp:
    """Build a one-qubit case kernel that applies ``gate``, or nothing."""
    block = Block(arg_types=[QubitType()])
    (qubit,) = block.args
    if gate is not None:
        op = gate(qubit)
        block.add_op(op)
        qubit = op.result
    block.add_op(ReturnOp(operands=[qubit]))
    return KernelOp(name, input_types=[QubitType()], result_types=[QubitType()], region=Region([block]))


class TInjectionLowering(LoweringPass):
    """Implement each ``magic.t`` with a ``magic.t_state``, Clifford gates, and a correction.

    The encoding is the identity: qubits stay qubits.  Every other operation
    is preserved.  The selector and the two case kernels are added once, and
    only when the module has a T gate.
    """

    pass_id = "qstack.t-injection"

    def prepare_run(self, module: ModuleOp) -> LoweringContext:
        context = super().prepare_run(module)
        if not any(isinstance(op, TOp) for op in module.walk()):
            return context
        stem = f"__qstack_{_FAMILY}_{context.pass_index}"
        selector = SelectorOp(f"{_FAMILY}.{context.pass_index}:correction", 1)
        context.compiler_callbacks["correction"] = selector
        context.helper_kernels.extend([_case_kernel(f"{stem}_identity", None), _case_kernel(f"{stem}_s", SOp)])
        context.data["t_injection_cases"] = {"0": f"{stem}_identity", "1": f"{stem}_s"}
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
            if isinstance(source, TOp):
                replacement = self._inject(source, operands[0], context)
            else:
                target_operations, outputs, kind = self.lower_operation(source, operands, context)
                replacement = self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)
            replacements.append(replacement)
            value_map.update(replacement.outputs)
        return replacements

    def _inject(self, source: TOp, qubit: SSAValue, context: LoweringContext) -> Replacement:
        """Return the fixup claim that injects one T gate."""
        magic = TStateOp()
        entangle = CxOp(qubit, magic.result)
        measure = MeasureOp(operand=entangle.target_out)
        selector = context.compiler_callbacks["correction"]
        assert isinstance(selector, SelectorOp)
        cases = {label: SymbolRefAttr(name) for label, name in context.data["t_injection_cases"].items()}
        select = SelectOp(
            callee=selector.sym_name.data,
            bit_operands=[measure.result],
            cases=cases,
            case_arguments=[entangle.control_out],
            result_types=[QubitType()],
        )
        for op in (magic, entangle, measure):
            op.location = source.location
        copy_operation_metadata(source, select)
        return Replacement(
            (source,),
            (magic, entangle, measure, select),
            ((source.qubit, qubit),),
            ((source.result, select.results[0]),),
            _CASE_TAGS,
            kind="fixup",
        )


def lower_t_injection(result: ModuleOp | CompilationResult, registry: CallbackRegistry) -> CompilationResult:
    """Return a module whose T gates are implemented by magic-state injection, and install its selector."""
    output = TInjectionLowering().run(result)
    _register_callbacks(registry)
    return output
