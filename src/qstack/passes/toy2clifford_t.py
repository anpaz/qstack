"""Lower the toy instruction set to Clifford+T: ``cliffords`` and ``magic.t``."""

from __future__ import annotations

from collections.abc import Sequence

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import Operation, SSAValue

from qstack.compilation import CompilationResult
from qstack.dialect.cliffords import CxOp, HOp, SOp, XOp
from qstack.dialect.magic import TOp
from qstack.dialect.toy import EntangleOp, FlipOp, MixOp, SkewOp
from qstack.passes.base import LoweringPass, copy_operation_metadata
from qstack.passes.contracts import QubitGroup


class ToyToCliffordTLowering(LoweringPass):
    """Operation-wise lowering from toy gates to Clifford+T gates."""

    pass_id = "qstack.toy-to-clifford-t"

    def operation_handlers(self):
        return {
            FlipOp: self._lower_flip,
            MixOp: self._lower_mix,
            SkewOp: self._lower_skew,
            EntangleOp: self._lower_entangle,
        }

    @staticmethod
    def _sequence(
        source: Operation,
        operands: tuple[SSAValue | QubitGroup, ...],
        target_types,
    ) -> tuple[Sequence[Operation], Sequence[SSAValue | QubitGroup]]:
        """Apply single-qubit gates of ``target_types``, in order, to the source's qubit."""
        value = operands[0]
        targets = []
        for target_type in target_types:
            target = target_type(value)
            copy_operation_metadata(source, target)
            targets.append(target)
            value = target.result
        return targets, (value,)

    def _lower_flip(self, source, operands, context):
        return self._sequence(source, operands, (XOp,))

    def _lower_mix(self, source, operands, context):
        return self._sequence(source, operands, (HOp,))

    def _lower_skew(self, source, operands, context):
        return self._sequence(source, operands, (HOp, SOp, TOp, HOp))

    def _lower_entangle(self, source, operands, context):
        target = CxOp(operands[0], operands[1])
        copy_operation_metadata(source, target)
        return [target], (target.control_out, target.target_out)


def lower_toy_to_clifford_t(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with toy operations lowered to Clifford+T gates."""
    return ToyToCliffordTLowering().run(result)
