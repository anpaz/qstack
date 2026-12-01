"""Build each encoded preparation from its state on one qubit and the code's encoder.

An encoding pass widens a preparation it cannot build, such as
``magic.t_state``, into a ``qec.factory`` that names the preparation and
spells out the code.  This pass builds every factory, for any stabilizer code
with one logical qubit.  For each logical result it emits:

.. code-block:: text

    %s = <the named preparation>        # |psi>, unencoded, on one qubit
    %a1, ..., %a(n-1) = qstack.alloc
    V on %s                              # nothing, z, s, or s then z
    U on %s, %a1, ..., %a(n-1)           # the code's encoder, in cliffords gates

``U`` is a Clifford with ``U Z_0 U^† = Z_L`` and ``U Z_i U^† = S_i`` for each
stabilizer, so it takes ``|0>|0...0>`` to logical zero.  stim synthesizes it
from those images and chooses the image of ``X_0`` itself:
``U^† X_L U`` is ``±X`` or ``±Y`` on wire 0, times ``Z`` on other wires,
which fix ``|0...0>``.  ``V`` is the diagonal gate that turns ``|1>`` into
that Pauli applied to ``|0>``, so ``U V`` takes ``|1>|0...0>`` to logical X
applied to logical zero, and ``U V (|psi>|0...0>) = E|psi>`` for every
``|psi>``.

The named preparation stays as it is, on one qubit, for a later pass to
implement in its instruction set: :mod:`qstack.passes.cliffords2atoms`, for
one, builds ``magic.t_state`` from ``sx`` and ``rz``.  Each replacement is a
claim of a ``preparation`` rule, which Quivalence checks by comparing the
state the target prepares with the factory's.
"""

from __future__ import annotations

from functools import cache

import stim
from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from qstack.dialect.cliffords import CxOp, HOp, SOp, ZOp
from qstack.dialect.core import AllocOp, PreparationOp
from qstack.dialect.qec import FactoryOp
from qstack.dialect.registry import get_isa_op
from qstack.encoding import Encoding
from qstack.passes.base import LoweringPass

_GATES = {"H": HOp, "S": SOp, "Z": ZOp, "CX": CxOp}

# The diagonal gate V on wire 0, by the sign and the Pauli (1 = X, 2 = Y) of U^† X_L U there.
_SEED = {(1, 1): (), (-1, 1): ("Z",), (1, 2): ("S",), (-1, 2): ("S", "Z")}


@cache
def encoder(encoding: Encoding) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """The gates ``V`` then ``U`` that encode wire 0's state into the code, as ``(gate, wires)`` in order."""
    images = [stim.PauliString(word) for word in (encoding.logical_z, *encoding.stabilizers)]
    tableau = stim.Tableau.from_stabilizers(images)
    logical_x = tableau.inverse()(stim.PauliString(encoding.logical_x))
    gates: list[tuple[str, tuple[int, ...]]] = [(gate, (0,)) for gate in _SEED[int(logical_x.sign.real), logical_x[0]]]
    for instruction in tableau.to_circuit("elimination"):
        targets = tuple(target.value for target in instruction.targets_copy())
        arity = 2 if instruction.name == "CX" else 1
        if instruction.name not in _GATES:
            raise ValueError(f"the synthesized encoder uses {instruction.name}, which has no cliffords gate")
        gates.extend((instruction.name, targets[i : i + arity]) for i in range(0, len(targets), arity))
    return tuple(gates)


class FactoryLowering(LoweringPass):
    """Replace each ``qec.factory`` with its preparation on one qubit per logical result and the code's encoder."""

    pass_id = "qstack.factories"

    def operation_handlers(self):
        return {FactoryOp: self._lower_factory}

    def _lower_factory(self, source, operands, context):
        encoding = source.encoding
        isa, _, name = source.preparation.data.partition(".")
        try:
            preparation = get_isa_op(isa, name)()
        except ValueError as exc:
            raise self.error(context, f"{source.name}: {exc}") from exc
        if not isinstance(preparation, PreparationOp):
            raise self.error(context, f"{source.name}: {source.preparation.data} is not a preparation")
        if len(preparation.results) * encoding.physical_qubits != len(source.results):
            raise self.error(context, f"{source.name}: {source.preparation.data} gives a different number of qubits")

        operations = [preparation]
        outputs = []
        for seed in preparation.results:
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
        return operations, tuple(outputs), "preparation"


def lower_factories(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with each ``qec.factory`` built from its preparation and the code's encoder."""
    return FactoryLowering().run(result)
