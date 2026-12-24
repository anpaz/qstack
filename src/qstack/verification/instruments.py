"""Project checked IR fragments into portable stabilizer verification requests."""

from __future__ import annotations

from dataclasses import replace
from itertools import product

from xdsl.context import Context
from xdsl.dialects.builtin import DictionaryAttr, ModuleOp, SymbolRefAttr
from xdsl.parser import Parser

from qstack.dialect.core import DecoderOp, SelectorOp
from qstack.encoding import Encoding
from qstack.verification.model import (
    Case,
    CaseTag,
    Circuit,
    DecoderPremise,
    DecoderUse,
    Encode,
    Gate,
    Instrument,
    InstrumentRule,
    Measurement,
    Pattern,
    Rule,
    Selection,
    ValueRef,
)
from qstack.verification.patterns import QUBIT, definition_pattern, extract_pattern, pattern_circuit
from qstack.verification.witness_check import _callback_sources, _declarations, _kernels


class UnsupportedInstrument(ValueError):
    """The fragment uses operations outside the instrument contract."""


def _single_operation(pattern: Pattern, name: str, inputs: tuple[str, ...], results: tuple[str, ...]) -> bool:
    if len(pattern.operations) != 1:
        return False
    op = pattern.operations[0]
    return (
        op.name == name
        and not op.hosts
        and pattern.inputs == inputs
        and op.operands == tuple(ValueRef("arg", i) for i in range(len(inputs)))
        and op.result_types == results
        and pattern.outputs == tuple(ValueRef("result", 0, i) for i in range(len(results)))
    )


def _prepares(pattern: Pattern) -> bool:
    """Whether a pattern is one ``alloc`` or one derived preparation, returning all its fresh qubits in order."""
    if len(pattern.operations) != 1 or pattern.inputs:
        return False
    op = pattern.operations[0]
    count = len(op.result_types)
    return (
        not op.hosts
        and not op.operands
        and count > 0
        and all(typ == QUBIT for typ in op.result_types)
        and pattern.outputs == tuple(ValueRef("result", 0, slot) for slot in range(count))
        and (op.name == "qstack.alloc" or definition_pattern(op, ()) is not None)
    )


def _project_encoder(
    rule: Rule,
    source: ModuleOp,
    target: ModuleOp,
    encoding: Encoding,
    target_hosts: dict[str, set[str]] | None,
) -> InstrumentRule:
    """Check an encoder rule's shape and project its encoder kernel for a backend.

    The source is one preparation: an operation with a definition, no
    operands and only qubit results.  The target is that same operation,
    unencoded, then one call per qubit it prepares, in order, each to the
    same kernel the step adds, passing that qubit and returning its bundle;
    the target's outputs are the bundles, in order.  The rule then holds
    under the step's encoding ``E`` if the kernel applies ``E`` to every
    state of its one input, which is what the projection asks a backend.
    The kernel's body must be fresh qubits and gates.
    """
    if encoding.is_identity or rule.callee is not None:
        raise ValueError("an encoder rule replaces one preparation under an encoding")
    if not _prepares(rule.source) or rule.source.operations[0].name == "qstack.alloc":
        raise ValueError("an encoder rule's source must be one derived preparation")
    (old,) = rule.source.operations
    count, width = len(old.result_types), encoding.physical_qubits
    operations = rule.target.operations
    if (
        rule.target.inputs
        or len(operations) != 1 + count
        or replace(operations[0], attributes=()) != replace(old, attributes=())
    ):
        raise ValueError("an encoder rule's target must begin with its source preparation, unencoded")
    callees = set()
    for index, call in enumerate(operations[1:]):
        properties = dict(call.properties)
        if (
            call.name != "qstack.call"
            or set(properties) != {"callee"}
            or call.operands != (ValueRef("result", 0, index),)
            or call.result_types != (QUBIT,) * width
            or call.hosts
        ):
            raise ValueError("an encoder rule's target must call one encoder kernel on each prepared qubit")
        callees.add(properties["callee"])
    bundles = tuple(ValueRef("result", 1 + index, slot) for index in range(count) for slot in range(width))
    if len(callees) != 1 or rule.target.outputs != bundles:
        raise ValueError("an encoder rule's target must return one bundle per prepared qubit, from one kernel")
    callee = Parser(Context(), callees.pop()).parse_attribute()
    assert isinstance(callee, SymbolRefAttr)
    name = callee.root_reference.data
    projector = _Projector(source, target, 1, "encoder", hosts=target_hosts)
    kernel = projector.helper_pattern(name)
    if kernel.inputs != (QUBIT,):
        raise ValueError(f"encoder kernel @{name} must take one qubit")
    outputs = projector.emit(kernel, (0,))
    if len(outputs) != width or projector.width != width:
        raise ValueError(f"encoder kernel @{name} must return every wire it allocates, one bundle")
    instrument = Instrument(projector.width, tuple(projector.operations), outputs)
    # The kernel's input is not encoded: it is checked under the identity, against E itself.
    return InstrumentRule(
        rule.id, "encoder", instrument, Encoding.identity(), Encode(name, 1, encoding), helpers=(name,)
    )


def check_case_tags(tags: tuple[CaseTag, ...], selects: list[tuple[DictionaryAttr, int]]) -> None:
    """Check that a rule's case tags are well formed for the selects of its target pattern.

    ``selects`` gives each select's case map and bit count, in pattern order.
    A tag names one of the selects and one of its cases; its outcomes name
    distinct bits of that select, each 0 or 1.  No value of a select's bits
    may agree with two of its tags.  Whether the tags cover every value is
    not checked here: a backend declines a reachable value that no tag claims.
    """
    by_select: dict[int, list[CaseTag]] = {}
    for tag in tags:
        if not 0 <= tag.select < len(selects):
            raise ValueError(f"case tag names select {tag.select}, but the rule has {len(selects)}")
        cases, bits = selects[tag.select]
        if tag.label not in cases.data:
            raise ValueError(f"case tag {tag.label!r} does not name a case of select {tag.select}")
        positions = [bit for bit, _ in tag.outcomes]
        if len(set(positions)) != len(positions) or any(
            not 0 <= bit < bits or value not in (0, 1) for bit, value in tag.outcomes
        ):
            raise ValueError(f"case tag {tag.label!r} assumes outcomes select {tag.select} cannot have")
        for other in by_select.setdefault(tag.select, []):
            if _overlap(tag.outcomes, other.outcomes):
                raise ValueError(
                    f"cases {other.label!r} and {tag.label!r} of select {tag.select} claim the same value"
                )
        by_select[tag.select].append(tag)


def _overlap(first: tuple[tuple[int, int], ...], second: tuple[tuple[int, int], ...]) -> bool:
    """Whether some value of the bits agrees with both sets of outcomes."""
    values = dict(first)
    return all(values.get(bit, value) == value for bit, value in second)


def check_decoder_premise(premise: DecoderPremise, bits: int) -> None:
    """Check that a decoder premise is made of signed Z-type words over the decoder's bits."""
    for word in (premise.logical_z, *premise.stabilizers):
        if len(word) != bits + 1 or word[0] not in "+-" or set(word[1:]) - set("IZ"):
            raise ValueError(f"decoder premise {word!r} is not a signed Z-type word over {bits} bits")


class _Projector:
    def __init__(
        self,
        source: ModuleOp,
        target: ModuleOp,
        width: int,
        kind: str,
        tags: tuple[CaseTag, ...] = (),
        premise: DecoderPremise | None = None,
        hosts: dict[str, set[str]] | None = None,
    ):
        self.kind = kind
        self.width = width
        self.tags = tags
        self.premise = premise
        self.depth = 0
        self.operations: list[Gate | Measurement | Selection] = []
        self.measurements = 0
        self.decoder: DecoderUse | None = None
        self.helpers: dict[str, None] = {}
        self.active_calls: set[str] = set()
        # The selects of the rule's target pattern, in order: each one's case map and bit count.
        self.selects: list[tuple[DictionaryAttr, int]] = []
        self.kernels = _kernels(target)
        self.introduced = self.kernels.keys() - _kernels(source).keys()
        previous = _declarations(source)
        self.callbacks = {
            str(SymbolRefAttr(name)): op for name, op in _declarations(target).items() if name not in previous
        }
        self.hosts = _callback_sources(target) if hosts is None else hosts

    def helper_pattern(self, name: str) -> Pattern:
        if name not in self.introduced:
            raise UnsupportedInstrument(f"@{name} is not an introduced helper")
        block = self.kernels[name].body.block
        body = tuple(block.ops)
        return extract_pattern(body[:-1], block.args, body[-1].operands, self.hosts)

    def select(self, properties: dict[str, str], operands: tuple[int, ...]) -> tuple[int, ...]:
        """Keep a select a pass introduced, with each case's circuit, for a backend to expand.

        Only the selects of the rule's own target pattern can be tagged; one
        in a helper gets no tags, so every backend declines it.
        """
        callback = self.callbacks.get(properties["callee"])
        if not isinstance(callback, SelectorOp):
            raise ValueError(f"{self.kind} requires a fresh selector")
        outcomes, wires = operands[: callback.input_count], operands[callback.input_count :]
        case_map = Parser(Context(), properties["cases"]).parse_attribute()
        assert isinstance(case_map, DictionaryAttr)
        index = None
        if not self.depth:
            index = len(self.selects)
            self.selects.append((case_map, len(outcomes)))
        cases = []
        for label, reference in case_map.data.items():
            assert isinstance(reference, SymbolRefAttr)
            name = reference.root_reference.data
            case = self.helper_pattern(name)
            try:
                circuit = pattern_circuit(case)
            except ValueError as exc:
                raise UnsupportedInstrument(f"case @{name} is not gate-only: {exc}") from exc
            if circuit.width != len(wires):
                raise ValueError(f"case @{name} has the wrong wire count")
            self.helpers[name] = None
            claims = tuple(tag.outcomes for tag in self.tags if tag.select == index and tag.label == label)
            cases.append(Case(label, name, circuit, claims))
        self.operations.append(Selection(callback.sym_name.data, outcomes, wires, tuple(cases)))
        return wires

    def emit(self, pattern: Pattern, arguments: tuple[int, ...]) -> tuple[int, ...]:
        values = {ValueRef("arg", i): item for i, item in enumerate(arguments)}
        types = {ValueRef("arg", i): typ for i, typ in enumerate(pattern.inputs)}
        for index, op in enumerate(pattern.operations):
            operands = tuple(values.pop(ref) for ref in op.operands)
            properties = dict(op.properties)
            for slot, typ in enumerate(op.result_types):
                types[ValueRef("result", index, slot)] = typ
            definition = None
            if op.gate is None and not op.hosts and self.kind in ("preparation", "fixup"):
                definition = definition_pattern(op, tuple(types[ref] for ref in op.operands))
            if definition is not None:
                # A derived operation, such as a magic state, stands for its definition.
                results = self.emit(definition, operands)
            elif op.gate is not None and not op.hosts and op.operands:
                self.operations.append(replace(op.gate, wires=operands))
                results = operands
            elif op.name == "qstack.alloc" and self.kind in ("preparation", "encoder", "fixup"):
                results = (self.width,)
                self.width += 1
            elif op.name == "qstack.measure" and self.kind in ("measurement", "preparation", "fixup"):
                self.operations.append(Measurement(operands[0]))
                results = (self.measurements,)
                self.measurements += 1
            elif op.name == "qstack.call" and self.kind in ("preparation", "fixup"):
                callee = Parser(Context(), properties["callee"]).parse_attribute()
                assert isinstance(callee, SymbolRefAttr)
                name = callee.root_reference.data
                if name in self.active_calls:
                    raise UnsupportedInstrument(f"recursive helper @{name}")
                helper = self.helper_pattern(name)
                if any(typ != QUBIT for typ in helper.inputs):
                    raise UnsupportedInstrument(f"helper @{name} takes classical inputs")
                self.helpers[name] = None
                self.active_calls.add(name)
                self.depth += 1
                results = self.emit(helper, operands)
                self.depth -= 1
                self.active_calls.remove(name)
            elif op.name == "qstack.decode" and self.kind == "measurement":
                callback = self.callbacks.get(properties["callee"])
                if not isinstance(callback, DecoderOp) or self.decoder is not None:
                    raise ValueError("measurement requires one fresh decoder")
                self.decoder = DecoderUse(callback.sym_name.data, operands, self.premise)
                results = (-1,)
            elif op.name == "qstack.select" and self.kind in ("preparation", "fixup"):
                results = self.select(properties, operands)
            else:
                raise UnsupportedInstrument(f"{self.kind} instrument cannot project {op.name}")
            for slot, value in enumerate(results):
                values[ValueRef("result", index, slot)] = value
            if len(results) != len(op.result_types):
                raise ValueError(f"{op.name} changed its result count")
        if len(values) != len(pattern.outputs) or set(values) != set(pattern.outputs):
            raise ValueError("instrument leaves live values outside its output boundary")
        return tuple(values[ref] for ref in pattern.outputs)


def project_instrument(
    rule: Rule,
    source: ModuleOp,
    target: ModuleOp,
    encoding: Encoding,
    *,
    target_hosts: dict[str, set[str]] | None = None,
) -> InstrumentRule:
    """Normalize a local quantum obligation and take helper bodies from the target IR.

    ``target_hosts`` is the target's :func:`_callback_sources`, when the
    caller has already found it.

    The selects a preparation or a fixup introduces are kept, each case with
    its circuit and the values its tags claim, for a backend to expand.  The
    tags and a measurement's decoder premise must be well formed, or the rule
    is refuted.
    """
    width = encoding.physical_qubits
    bit = "!qstack.bit"
    logical: Circuit | Instrument | Encode | None = None
    if rule.kind == "measurement":
        if encoding.is_identity or not _single_operation(rule.source, "qstack.measure", (QUBIT,), (bit,)):
            raise ValueError("measurement must replace one logical measurement under an encoding")
        inputs, output_count = width, 1
    elif rule.kind == "preparation":
        # The target prepares, in the code, the state the source's definition prepares from |0...0>.
        if not _prepares(rule.source):
            raise ValueError("preparation must replace one alloc or one derived preparation")
        prepared = _Projector(source, target, 0, "preparation", hosts=target_hosts)
        logical_outputs = prepared.emit(rule.source, ())
        if any(not isinstance(op, Gate) for op in prepared.operations):
            raise UnsupportedInstrument("a preparation's definition measures or selects")
        logical = Instrument(prepared.width, tuple(prepared.operations), logical_outputs)
        inputs, output_count = 0, width * len(logical_outputs)
    elif rule.kind == "encoder":
        return _project_encoder(rule, source, target, encoding, target_hosts)
    else:
        # A gate-only source; an empty one is a claim against the identity.
        logical = pattern_circuit(rule.source)
        if not logical.width:
            raise ValueError("fixup requires at least one logical qubit")
        inputs = output_count = width * logical.width

    if rule.callee is not None or rule.target.inputs != (QUBIT,) * inputs:
        raise ValueError(f"{rule.kind} has the wrong target input boundary")
    if rule.case_tags and rule.kind not in ("preparation", "fixup"):
        raise ValueError("only a preparation or a fixup tags the cases of a select")
    if rule.decoder_premise is not None and rule.kind != "measurement":
        raise ValueError("only a measurement states a premise for its decoder")
    projector = _Projector(source, target, inputs, rule.kind, rule.case_tags, rule.decoder_premise, target_hosts)
    outputs = projector.emit(rule.target, tuple(range(inputs)))
    check_case_tags(rule.case_tags, projector.selects)
    if len(outputs) != output_count:
        raise ValueError(f"{rule.kind} has the wrong target output boundary")
    if rule.kind == "preparation":
        measured = {op.wire for op in projector.operations if isinstance(op, Measurement)}
        if set(outputs) | measured != set(range(projector.width)):
            raise ValueError("a preparation must return or measure every wire it allocates")
    if rule.kind == "measurement":
        decoder = projector.decoder
        if (
            outputs != (-1,)
            or decoder is None
            or set(decoder.outcomes) != set(range(width))
            or len(decoder.outcomes) != width
        ):
            raise ValueError("measurement must decode all physical results into one bit")
        if decoder.premise is not None:
            check_decoder_premise(decoder.premise, len(decoder.outcomes))
        outputs = ()
    if rule.kind == "fixup" and not any(isinstance(op, Selection) for op in projector.operations):
        raise ValueError("fixup requires a selector")
    instrument = Instrument(projector.width, tuple(projector.operations), outputs)
    return InstrumentRule(
        rule.id,
        rule.kind,
        instrument,
        encoding,
        logical,
        projector.decoder,
        tuple(projector.helpers),
    )


_MAX_ENUMERATED_BITS = 12


def selector_table(selection: Selection) -> dict[str, str] | None:
    """What the selector must return, read off the case tags, or ``None`` when tags cannot say.

    On each value of its bits a tag claims, the selector must return that
    tag's case.  Values no tag claims get no row: the backends that checked
    the rule found them unreachable.  A tag that leaves more than
    ``_MAX_ENUMERATED_BITS`` bits open gives too many rows to list, so the
    select gets no table.
    """
    bits = len(selection.outcomes)
    rows: dict[str, str] = {}
    for case in selection.cases:
        for claim in case.claims:
            fixed = dict(claim)
            if bits - len(fixed) > _MAX_ENUMERATED_BITS:
                return None
            open_bits = [bit for bit in range(bits) if bit not in fixed]
            for values in product((0, 1), repeat=len(open_bits)):
                value = {**fixed, **dict(zip(open_bits, values))}
                rows["".join(str(value[bit]) for bit in range(bits))] = case.label
    return rows


def selections(rule: InstrumentRule) -> tuple[Selection, ...]:
    """The selects of a projected rule, in order."""
    return tuple(op for op in rule.target.operations if isinstance(op, Selection))
