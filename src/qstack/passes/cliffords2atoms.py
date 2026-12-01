"""Lower the canonical Clifford dialect to the neutral-atom gate set."""

from __future__ import annotations

import math

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import Operation, SSAValue

from qstack.compilation import CompilationResult
from qstack.dialect.atoms import CzOp as AtomsCzOp
from qstack.dialect.atoms import RzOp, SxOp
from qstack.dialect.cliffords import CxOp, CzOp, HOp, SOp, XOp, YOp, ZOp
from qstack.dialect.core import AllocOp
from qstack.dialect.magic import TStateOp
from qstack.passes.base import LoweringPass, copy_operation_metadata


class CliffordsToAtomsLowering(LoweringPass):
    """Operation-wise lowering from canonical Cliffords to atom operations."""

    pass_id = "qstack.cliffords-to-atoms"

    def operation_handlers(self):
        return {
            XOp: self._lower_x,
            YOp: self._lower_y,
            ZOp: self._lower_z,
            SOp: self._lower_s,
            HOp: self._lower_h,
            CzOp: self._lower_cz,
            CxOp: self._lower_cx,
            TStateOp: self._lower_t_state,
        }

    @staticmethod
    def _h_sequence(qubit: SSAValue) -> tuple[list[Operation], SSAValue]:
        rz_before = RzOp(qubit, math.pi / 2)
        sx = SxOp(rz_before.result)
        rz_after = RzOp(sx.result, math.pi / 2)
        return [rz_before, sx, rz_after], rz_after.result

    @staticmethod
    def _finish(source, operations, *outputs):
        for target in operations:
            target.location = source.location
        operations[-1].attributes.update(source.attributes)
        return operations, tuple(outputs)

    def _lower_t_state(self, source, operands, context):
        """Prepare ``T|+>`` on a fresh qubit, up to a global phase, as a preparation rule.

        ``sx`` takes ``|0>`` to the -Y axis of the Bloch sphere, and ``rz(3π/4)`` turns it to ``T|+>``.
        """
        allocation = AllocOp()
        sx = SxOp(allocation.result)
        rz = RzOp(sx.result, 3 * math.pi / 4)
        rz.result.name_hint = source.result.name_hint
        operations, outputs = self._finish(source, [allocation, sx, rz], rz.result)
        return operations, outputs, "preparation"

    def _lower_x(self, source, operands, context):
        first = SxOp(operands[0])
        second = SxOp(first.result)
        return self._finish(source, [first, second], second.result)

    def _lower_y(self, source, operands, context):
        first = SxOp(operands[0])
        second = SxOp(first.result)
        rz = RzOp(second.result, math.pi)
        return self._finish(source, [first, second, rz], rz.result)

    def _lower_z(self, source, operands, context):
        target = RzOp(operands[0], math.pi)
        copy_operation_metadata(source, target)
        return [target], (target.result,)

    def _lower_s(self, source, operands, context):
        target = RzOp(operands[0], math.pi / 2)
        copy_operation_metadata(source, target)
        return [target], (target.result,)

    def _lower_h(self, source, operands, context):
        operations, result = self._h_sequence(operands[0])
        return self._finish(source, operations, result)

    def _lower_cz(self, source, operands, context):
        target = AtomsCzOp(operands[0], operands[1])
        copy_operation_metadata(source, target)
        return [target], (target.control_out, target.target_out)

    def _lower_cx(self, source, operands, context):
        before, target = self._h_sequence(operands[1])
        cz = AtomsCzOp(operands[0], target)
        after, target = self._h_sequence(cz.target_out)
        return self._finish(source, [*before, cz, *after], cz.control_out, target)


def lower_cliffords_to_atoms(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with canonical Cliffords lowered to atom gates."""
    return CliffordsToAtomsLowering().run(result)
