"""Implement each factory by preparing its state unencoded and then encoding it.

An encoding pass widens a preparation it cannot build, such as
``magic.t_state``, into a ``qec.factory`` that names the preparation and
spells out the code.  This pass implements every factory the simplest way,
for any stabilizer code with one logical qubit:

.. code-block:: text

    %s = <the named preparation>        # |psi>, unencoded, one qubit per logical result
    %b = qstack.encode %s                   # E|psi>, one bundle per logical result

That is the factory's definition, :meth:`qstack.dialect.qec.FactoryOp.definition`.
It is not fault tolerant: an error on ``%s`` before or during encoding is an
error on the logical state.  The replacement is a claim of an ``unfold`` rule,
which the verifier checks against the factory's definition.  The named
preparation stays for a later pass to implement in its instruction set, and
:mod:`qstack.passes.encodings` replaces ``qstack.encode`` with a circuit.
"""

from __future__ import annotations

from xdsl.dialects.builtin import ModuleOp

from qstack.compilation import CompilationResult
from qstack.dialect.qec import FactoryOp
from qstack.passes.base import LoweringPass


class FactoryLowering(LoweringPass):
    """Replace each ``qec.factory`` with its definition: its named preparation followed by ``qstack.encode``."""

    pass_id = "qstack.factories"

    def operation_handlers(self):
        return {FactoryOp: self._lower_factory}

    def _lower_factory(self, source, operands, context):
        try:
            operations, outputs = source.definition(operands)
        except ValueError as exc:
            raise self.error(context, f"{source.name}: {exc}") from exc
        for operation in operations:
            operation.location = source.location
        for old, new in zip(source.results, outputs, strict=True):
            new.name_hint = old.name_hint
        return operations, tuple(outputs), "unfold"


def lower_factories(result: ModuleOp | CompilationResult) -> CompilationResult:
    """Return a fresh module with each ``qec.factory`` replaced by its preparation and ``qstack.encode``."""
    return FactoryLowering().run(result)
