"""Lower the Toffoli gate, ``magic.ccx``, to Clifford gates and seven T gates.

The decomposition is the standard one (Nielsen and Chuang, Figure 4.9), with
T dagger written as Z, S and T.  Every other operation is kept, so the result
is a Clifford+T program when the source has only ``cliffords`` and ``magic``
gates.
"""

from __future__ import annotations

from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from qstack.dialect.cliffords import CxOp, HOp, SOp, ZOp
from qstack.dialect.magic import CcxOp, TOp
from qstack.passes.base import LoweringPass, copy_operation_metadata

# T dagger, up to a global phase: Z S T is diag(1, -i e^{i pi/4}) = diag(1, e^{-i pi/4}).
_TDG = (ZOp, SOp, TOp)

# The decomposition, on wires 0 and 1 (the controls) and 2 (the target).
_DECOMPOSITION = (
    (HOp, 2), (CxOp, 1, 2), *((g, 2) for g in _TDG), (CxOp, 0, 2), (TOp, 2), (CxOp, 1, 2),
    *((g, 2) for g in _TDG), (CxOp, 0, 2), (TOp, 1), (TOp, 2), (HOp, 2), (CxOp, 0, 1), (TOp, 0),
    *((g, 1) for g in _TDG), (CxOp, 0, 1),
)  # fmt: skip


class CcxToCliffordTLowering(LoweringPass):
    """Operation-wise lowering of ``magic.ccx`` to Clifford gates and ``magic.t``."""

    pass_id = "qstack.ccx-to-clifford-t"

    def operation_handlers(self):
        return {CcxOp: self._lower_ccx}

    @staticmethod
    def _lower_ccx(source, operands, context):
        wires = list(operands)
        targets = []
        for gate, *positions in _DECOMPOSITION:
            target = gate(*(wires[position] for position in positions))
            copy_operation_metadata(source, target)
            targets.append(target)
            for position, result in zip(positions, target.results, strict=True):
                wires[position] = result
        return targets, tuple(wires)


def lower_ccx_to_clifford_t(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with each Toffoli gate lowered to Clifford gates and T."""
    return CcxToCliffordTLowering().run(result)
