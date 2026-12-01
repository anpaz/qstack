"""Schedule logical syndrome extraction before selecting a physical code."""

from __future__ import annotations

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import SSAValue

from qstack.compilation import CompilationResult
from qstack.dialect.core import AllocOp, UnitaryGateOp
from qstack.dialect.qec import SyndromeExtractionOp
from qstack.passes.base import LoweringPass
from qstack.passes.contracts import Replacement


class InjectSyndromeExtraction(LoweringPass):
    """Schedule syndrome extraction after each allocation and on each gate output.

    The pass preserves representation.  Each extraction is an insertion: a
    replacement with no source operations on one live qubit.  A code lowering
    later implements every extraction as measurement followed by correction, so
    no separate recovery is scheduled before measurement; the code's decoder
    corrects the measured bits.
    """

    pass_id = "qstack.inject-syndrome-extraction"

    def lower_body(self, operations, inputs, context) -> list[Replacement]:
        value_map = dict(inputs)
        replacements = []

        def insert(value: SSAValue, location) -> None:
            before = value_map[value]
            op = SyndromeExtractionOp(before)
            op.location = location
            replacements.append(
                Replacement((), (op,), ((value, before),), ((value, op.result),), kind="identity_insertion")
            )
            value_map[value] = op.result

        for source in operations:
            operands = tuple(value_map[value] for value in source.operands)
            target_operations, outputs, kind = self.lower_operation(source, operands, context)
            replacement = self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)
            replacements.append(replacement)
            value_map.update(replacement.outputs)
            if isinstance(source, (AllocOp, UnitaryGateOp)) and not isinstance(source, SyndromeExtractionOp):
                for result in source.results:
                    insert(result, source.location)
        return replacements


def inject_syndrome_extraction(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a new step with logical syndrome extraction scheduled."""
    return InjectSyndromeExtraction().run(result)
