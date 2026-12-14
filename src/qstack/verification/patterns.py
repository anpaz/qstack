"""Extract and normalize concrete rule graphs without trusting a pass."""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Sequence

from xdsl.context import Context
from xdsl.ir import Attribute, Block, Operation, SSAValue
from xdsl.parser import Parser

from qstack.callbacks import resolve_callback
from qstack.dialect.core import BitType, CallOp, DecodeOp, DerivedOp, QubitType, SelectOp, UnitaryGateOp
from qstack.dialect.registry import get_isa_op
from qstack.verification.model import Circuit, Gate, Pattern, PatternOp, ValueRef

QUBIT = "!qstack.qubit"
_TYPES = {QUBIT: QubitType, "!qstack.bit": BitType}


def has_qubits(pattern: Pattern) -> bool:
    return QUBIT in pattern.inputs or any(QUBIT in op.result_types for op in pattern.operations)


def operation_sources(op: Operation, sources: Mapping[str, set[str]]) -> tuple[str, ...]:
    used: set[str] = set()
    if isinstance(op, (DecodeOp, SelectOp)):
        used.add(resolve_callback(op.callee.root_reference.data).source)
    if isinstance(op, CallOp):
        used.update(sources[op.callee.root_reference.data])
    if isinstance(op, SelectOp):
        for case in op.cases.data.values():
            used.update(sources[case.root_reference.data])
    return tuple(sorted(used))


def _check_connected(pattern: Pattern) -> None:
    """Require every operation of a pattern to reach its outputs, unless it gives no results.

    Valid closed regions end in a return; open regions end at output ports.
    """
    reached: set[int] = set()
    pending = [ref.index for ref in pattern.outputs if ref.kind == "result"]
    pending.extend(index for index, op in enumerate(pattern.operations) if not op.result_types)
    while pending:
        index = pending.pop()
        if index not in reached:
            reached.add(index)
            pending.extend(ref.index for ref in pattern.operations[index].operands if ref.kind == "result")
    if len(reached) != len(pattern.operations):
        raise ValueError("pattern contains operations disconnected from its outputs")


def extract_pattern(
    region: Sequence[Operation],
    inputs: Sequence[SSAValue],
    outputs: Sequence[SSAValue],
    sources: Mapping[str, set[str]],
) -> Pattern:
    """Read an actual IR fragment, its operations in block order, as a graph with numbered boundary ports.

    Only the SSA names are replaced, by boundary ports and producers' positions;
    the operations keep the fragment's order, so the same fragment in another
    order is another pattern.
    """
    refs = {value: ValueRef("arg", index) for index, value in enumerate(inputs)}
    operations: list[PatternOp] = []
    for op in region:
        try:
            operands = tuple(refs[value] for value in op.operands)
        except KeyError as exc:
            raise ValueError("pattern operand is outside its boundary") from exc
        gate = Gate.from_op(op, ()) if isinstance(op, UnitaryGateOp) else None
        operations.append(
            PatternOp(
                op.name,
                operands,
                tuple(str(value.type) for value in op.results),
                tuple((name, str(value)) for name, value in sorted(op.properties.items())),
                tuple((name, str(value)) for name, value in sorted(op.attributes.items())),
                gate,
                operation_sources(op, sources),
            )
        )
        for slot, value in enumerate(op.results):
            refs[value] = ValueRef("result", len(operations) - 1, slot)
    try:
        result_refs = tuple(refs[value] for value in outputs)
    except KeyError as exc:
        raise ValueError("pattern output is outside its boundary") from exc
    pattern = Pattern(tuple(str(value.type) for value in inputs), tuple(operations), result_refs)
    _check_connected(pattern)
    return pattern


SiteForm = tuple
"""The value :func:`site_form` returns."""


def site_form(
    region: Sequence[Operation],
    inputs: Sequence[SSAValue],
    outputs: Sequence[SSAValue],
    sources: Mapping[str, set[str]],
) -> SiteForm | None:
    """A fragment with each value replaced by its boundary port or producer, to compare with ``==``.

    Each operation, in block order, becomes its name, its operands' ports
    or producers, its result types, its properties and attributes, and its
    callback sources, with types and attributes kept as xDSL objects.
    Comparing two forms never prints anything.  Equal forms extract to
    equal patterns, except that xDSL compares attributes as values: a float
    ``-0.0`` equals ``0.0``.  The same fragment in another block order has
    another form.  Returns ``None`` when the fragment uses a value outside
    its boundary, which :func:`extract_pattern` reports.
    """
    refs: dict[SSAValue, int | tuple[int, int]] = {value: index for index, value in enumerate(inputs)}
    operations = []
    for position, op in enumerate(region):
        try:
            operands = tuple(refs[value] for value in op.operands)
        except KeyError:
            return None
        operations.append(
            (
                op.name,
                operands,
                tuple(result.type for result in op.results),
                tuple(sorted(op.properties.items())),
                tuple(sorted(op.attributes.items())),
                operation_sources(op, sources),
            )
        )
        for slot, result in enumerate(op.results):
            refs[result] = (position, slot)
    try:
        result_refs = tuple(refs[value] for value in outputs)
    except KeyError:
        return None
    return tuple(value.type for value in inputs), tuple(operations), result_refs


def _type(name: str) -> Attribute:
    try:
        return _TYPES[name]()
    except KeyError as exc:
        raise ValueError(f"a definition cannot take or give {name}") from exc


def definition_pattern(op: PatternOp, operand_types: Sequence[str]) -> Pattern | None:
    """The definition of a pattern's operation, as a pattern on its operands, or ``None`` if it has none.

    The operation is rebuilt from its name, properties and types through the
    ISA dialect registry, so its definition comes from its dialect, never
    from the pass.  Operations outside the registered ISA dialects, such as
    ``qstack.alloc``, have no definition.
    """
    isa, _, name = op.name.partition(".")
    try:
        op_type = get_isa_op(isa, name)
    except ValueError:
        return None
    if not issubclass(op_type, DerivedOp):
        return None
    block = Block(arg_types=[_type(typ) for typ in operand_types])
    instance = op_type.create(
        operands=list(block.args),
        properties={key: Parser(Context(), value).parse_attribute() for key, value in op.properties},
        result_types=[_type(typ) for typ in op.result_types],
    )
    operations, outputs = instance.definition(block.args)
    return extract_pattern(operations, block.args, outputs, {})


def pattern_circuit(pattern: Pattern) -> Circuit:
    """Project a gate-only pattern to the portable circuit backend contract."""
    if any(typ != QUBIT for typ in pattern.inputs):
        raise ValueError("gate rule has non-qubit inputs")
    live = {ValueRef("arg", index): index for index in range(len(pattern.inputs))}
    gates = []
    for index, op in enumerate(pattern.operations):
        if op.gate is None or op.hosts or any(typ != QUBIT for typ in op.result_types):
            raise ValueError("gate rule contains a nonunitary operation")
        if len(op.operands) != len(op.result_types):
            raise ValueError("gate does not thread its wires")
        try:
            wires = tuple(live.pop(ref) for ref in op.operands)
        except KeyError as exc:
            raise ValueError("gate rule consumes an unavailable wire") from exc
        gates.append(replace(op.gate, wires=wires))
        for slot, wire in enumerate(wires):
            live[ValueRef("result", index, slot)] = wire
    if len(pattern.outputs) != len(pattern.inputs) or set(pattern.outputs) != set(live):
        raise ValueError("gate rule output boundary does not preserve its wires")
    # A boundary permutation is part of the rule, not an ignored renaming.
    order = [live[ref] for ref in pattern.outputs]
    swap = (
        ((1.0, 0.0), (0.0, 0.0), (0.0, 0.0), (0.0, 0.0)),
        ((0.0, 0.0), (0.0, 0.0), (1.0, 0.0), (0.0, 0.0)),
        ((0.0, 0.0), (1.0, 0.0), (0.0, 0.0), (0.0, 0.0)),
        ((0.0, 0.0), (0.0, 0.0), (0.0, 0.0), (1.0, 0.0)),
    )
    for desired in range(len(order)):
        actual = order[desired]
        if desired != actual:
            gates.append(Gate("qstack.swap", (desired, actual), (), swap))
            order = [actual if wire == desired else desired if wire == actual else wire for wire in order]
    return Circuit(len(pattern.inputs), tuple(gates))
