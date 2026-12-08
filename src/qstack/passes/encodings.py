"""Replace each ``qec.encode`` with a Clifford encoder for its stabilizer code.

For each input qubit ``%s`` of a ``qec.encode``, this pass emits:

.. code-block:: text

    %a1, ..., %a(n-1) = qstack.alloc
    V on %s                              # nothing, z, s, or s then z
    U on %s, %a1, ..., %a(n-1)           # the code's encoder, in cliffords gates

:func:`qstack.encoding.encoder` synthesizes ``V`` and ``U`` from the code, for
any stabilizer code with one logical qubit, so that ``U V (|psi>|0...0>) =
E|psi>`` for every ``|psi>``.  Each replacement is a claim of an ``encoder``
rule, which names no state: a backend checks that the circuit encodes every
input state, once per code.
"""

from __future__ import annotations

from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from qstack.dialect.cliffords import CxOp, HOp, SOp, ZOp
from qstack.dialect.core import AllocOp
from qstack.dialect.qec import EncodeOp
from qstack.encoding import encoder
from qstack.passes.base import LoweringPass

_GATES = {"H": HOp, "S": SOp, "Z": ZOp, "CX": CxOp}


class EncodingLowering(LoweringPass):
    """Replace each ``qec.encode`` with fresh wires and the code's encoder on each input."""

    pass_id = "qstack.encodings"

    def operation_handlers(self):
        return {EncodeOp: self._lower_encode}

    def _lower_encode(self, source, operands, context):
        encoding = source.encoding
        operations = []
        outputs = []
        for seed in operands:
            allocations = [AllocOp() for _ in range(encoding.physical_qubits - 1)]
            operations.extend(allocations)
            wires = [seed, *(allocation.result for allocation in allocations)]
            for gate, targets in encoder(encoding):
                op = _GATES[gate](*(wires[target] for target in targets))
                operations.append(op)
                for target, result in zip(targets, op.results, strict=True):
                    wires[target] = result
            outputs.extend(wires)
        for operation in operations:
            operation.location = source.location
        for old, new in zip(source.results, outputs, strict=True):
            new.name_hint = old.name_hint
        return operations, tuple(outputs), "encoder"


def lower_encodings(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with each ``qec.encode`` replaced by the code's encoder."""
    return EncodingLowering().run(result)
