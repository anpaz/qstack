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


def canonical_pattern(pattern: Pattern) -> Pattern:
    """Number graph nodes from ordered outputs, respecting data and host wires.

    Independent operations may appear in either textual order. Following
    producers backwards gives the same numbering in either case, while host
    predecessors retain the order of operations that may share callback state.
    """
    return _canonical(pattern)[0]


def canonical_order(pattern: Pattern) -> tuple[int, ...]:
    """The position each of a pattern's operations takes in its canonical pattern."""
    mapping = _canonical(pattern)[1]
    return tuple(mapping[index] for index in range(len(pattern.operations)))


def _canonical(pattern: Pattern) -> tuple[Pattern, dict[int, int]]:
    predecessors: dict[int, list[int]] = {}
    last: dict[str, int] = {}
    for index, op in enumerate(pattern.operations):
        predecessors[index] = [last[source] for source in op.hosts if source in last]
        for source in op.hosts:
            last[source] = index
    mapping: dict[int, int] = {}
    operations: list[PatternOp] = []

    def reference(ref: ValueRef) -> None:
        if ref.kind == "arg":
            if ref.slot != 0 or not 0 <= ref.index < len(pattern.inputs):
                raise ValueError("invalid pattern input reference")
        elif ref.kind != "result" or not 0 <= ref.index < len(pattern.operations):
            raise ValueError("invalid pattern operation reference")
        elif not 0 <= ref.slot < len(pattern.operations[ref.index].result_types):
            raise ValueError("invalid pattern result reference")

    def mapped(ref: ValueRef) -> ValueRef:
        return ref if ref.kind == "arg" else ValueRef("result", mapping[ref.index], ref.slot)

    def visit(index: int) -> None:
        visiting: set[int] = set()
        pending = [(index, False)]
        while pending:
            current, expanded = pending.pop()
            if current in mapping:
                continue
            op = pattern.operations[current]
            if expanded:
                mapping[current] = len(operations)
                operations.append(replace(op, operands=tuple(mapped(ref) for ref in op.operands)))
                visiting.remove(current)
                continue
            if current in visiting:
                raise ValueError("cyclic rule pattern")
            visiting.add(current)
            for ref in op.operands:
                reference(ref)
            dependencies = [*predecessors[current], *(ref.index for ref in op.operands if ref.kind == "result")]
            pending.append((current, True))
            pending.extend((dependency, False) for dependency in reversed(dependencies))

    def value(ref: ValueRef) -> ValueRef:
        reference(ref)
        if ref.kind == "result":
            visit(ref.index)
        return mapped(ref)

    outputs = tuple(value(ref) for ref in pattern.outputs)
    # Valid closed regions end in a return; open regions end at output ports.
    for index, op in enumerate(pattern.operations):
        if not op.result_types:
            visit(index)
    if len(mapping) != len(pattern.operations):
        raise ValueError("pattern contains operations disconnected from its outputs")
    return Pattern(pattern.inputs, tuple(operations), outputs), mapping


def extract_pattern(
    region: Sequence[Operation],
    inputs: Sequence[SSAValue],
    outputs: Sequence[SSAValue],
    sources: Mapping[str, set[str]],
    *,
    canonical: bool = True,
) -> Pattern:
    """Read an actual IR fragment, its operations in block order, as a graph with numbered boundary ports.

    The graph is canonical unless ``canonical`` is false, when its operations
    keep the fragment's order.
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
    return canonical_pattern(pattern) if canonical else pattern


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
