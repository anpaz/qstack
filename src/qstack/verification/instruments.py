"""Project checked IR fragments into portable stabilizer verification requests."""

from __future__ import annotations

from dataclasses import replace
from itertools import product
from typing import Iterator

from xdsl.context import Context
from xdsl.dialects.builtin import DictionaryAttr, ModuleOp, SymbolRefAttr
from xdsl.parser import Parser

from qstack.dialect.core import DecoderOp, SelectorOp
from qstack.encoding import Encoding
from qstack.verification.model import (
    CaseTag,
    Circuit,
    Correction,
    DecoderUse,
    Gate,
    Instrument,
    InstrumentRule,
    Measurement,
    Pattern,
    Preparation,
    Rule,
    Selection,
    ValueRef,
)
from qstack.verification.patterns import QUBIT, extract_pattern, pattern_circuit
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


def _prepared_state(pattern: Pattern) -> Preparation | None:
    """The state a pattern of one preparation gives its outputs, or ``None`` if it is not one."""
    if len(pattern.operations) != 1 or pattern.inputs:
        return None
    op = pattern.operations[0]
    count = len(op.result_types)
    if (
        op.gate is None
        or op.hosts
        or op.operands
        or not count
        or any(typ != QUBIT for typ in op.result_types)
        or pattern.outputs != tuple(ValueRef("result", 0, slot) for slot in range(count))
        or len(op.gate.matrix) != 2**count
        or any(len(row) != 1 for row in op.gate.matrix)
    ):
        return None
    return Preparation(op.name, tuple(range(count)), tuple(row[0] for row in op.gate.matrix))


def _case_tags(tags: tuple[CaseTag, ...], cases: DictionaryAttr, width: int, bits: int) -> dict[str, CaseTag]:
    """Check a rule's case tags against the select they tag, and key them by label.

    A tag names a case of the select.  Its error names one of the select's
    ``width`` case arguments, and its outcomes name distinct bits among the
    select's ``bits``, each with the value 0 or 1.
    """
    result: dict[str, CaseTag] = {}
    for tag in tags:
        if tag.label not in cases.data or tag.label in result:
            raise ValueError(f"case tag {tag.label!r} does not name one case of the select")
        if tag.fixes is not None and (not 0 <= tag.fixes[0] < width or tag.fixes[1] not in ("X", "Y", "Z")):
            raise ValueError(f"select case {tag.label!r} fixes an error the select cannot have")
        positions = [bit for bit, _ in tag.outcomes]
        if len(set(positions)) != len(positions) or any(
            not 0 <= bit < bits or value not in (0, 1) for bit, value in tag.outcomes
        ):
            raise ValueError(f"select case {tag.label!r} assumes outcomes the select cannot have")
        result[tag.label] = tag
    return result


class _Projector:
    def __init__(self, source: ModuleOp, target: ModuleOp, width: int, kind: str, case_tags: tuple[CaseTag, ...]):
        self.kind = kind
        self.width = width
        self.case_tags = case_tags
        self.depth = 0
        self.operations: list[Gate | Preparation | Measurement | Selection] = []
        self.measurements = 0
        self.decoder: DecoderUse | None = None
        self.helpers: dict[str, None] = {}
        self.active_calls: set[str] = set()
        self.kernels = _kernels(target)
        self.introduced = self.kernels.keys() - _kernels(source).keys()
        previous = _declarations(source)
        self.callbacks = {
            str(SymbolRefAttr(name)): op for name, op in _declarations(target).items() if name not in previous
        }
        self.hosts = _callback_sources(target)

    def helper_pattern(self, name: str) -> Pattern:
        if name not in self.introduced:
            raise UnsupportedInstrument(f"@{name} is not an introduced helper")
        block = self.kernels[name].body.block
        body = tuple(block.ops)
        return extract_pattern(body[:-1], block.args, body[-1].operands, self.hosts)

    def emit(self, pattern: Pattern, arguments: tuple[int, ...]) -> tuple[int, ...]:
        values = {ValueRef("arg", i): item for i, item in enumerate(arguments)}
        for index, op in enumerate(pattern.operations):
            operands = tuple(values.pop(ref) for ref in op.operands)
            properties = dict(op.properties)
            if op.gate is not None and not op.hosts and not op.operands and self.kind in ("fixup", "preparation"):
                # A preparation: fresh wires in the state its single-column matrix gives.
                results = tuple(range(self.width, self.width + len(op.result_types)))
                state = tuple(row[0] for row in op.gate.matrix)
                if any(len(row) != 1 for row in op.gate.matrix) or len(state) != 2 ** len(results):
                    raise ValueError(f"{op.name} does not prepare a state of its result width")
                self.width += len(results)
                self.operations.append(Preparation(op.gate.name, results, state))
            elif op.gate is not None and not op.hosts and op.operands:
                self.operations.append(replace(op.gate, wires=operands))
                results = operands
            elif op.name == "qstack.alloc" and self.kind in ("allocation", "preparation", "fixup"):
                results = (self.width,)
                self.width += 1
            elif op.name == "qstack.measure" and self.kind in ("measurement", "fixup"):
                self.operations.append(Measurement(operands[0]))
                results = (self.measurements,)
                self.measurements += 1
            elif op.name == "qstack.call" and self.kind == "fixup":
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
                self.decoder = DecoderUse(callback.sym_name.data, operands)
                results = (-1,)
            elif op.name == "qstack.select" and self.kind == "fixup":
                if self.depth:
                    raise UnsupportedInstrument("a fixup's select must be in its rule's target pattern")
                callback = self.callbacks.get(properties["callee"])
                if not isinstance(callback, SelectorOp):
                    raise ValueError("fixup requires a fresh selector")
                outcomes, wires = operands[: callback.input_count], operands[callback.input_count :]
                case_map = Parser(Context(), properties["cases"]).parse_attribute()
                assert isinstance(case_map, DictionaryAttr)
                tags = _case_tags(self.case_tags, case_map, len(wires), len(outcomes))
                cases = {}
                for label, reference in case_map.data.items():
                    assert isinstance(reference, SymbolRefAttr)
                    name = reference.root_reference.data
                    case = self.helper_pattern(name)
                    try:
                        circuit = pattern_circuit(case)
                    except ValueError as exc:
                        raise UnsupportedInstrument(f"correction @{name} is not gate-only: {exc}") from exc
                    if circuit.width != len(wires):
                        raise ValueError(f"correction @{name} has the wrong wire count")
                    tag = tags.get(label, CaseTag(label))
                    cases[label] = Correction(name, circuit, tag.fixes, tag.outcomes)
                self.operations.append(Selection(callback.sym_name.data, outcomes, wires, cases))
                results = wires
            else:
                raise UnsupportedInstrument(f"{self.kind} instrument cannot project {op.name}")
            for slot, value in enumerate(results):
                values[ValueRef("result", index, slot)] = value
            if len(results) != len(op.result_types):
                raise ValueError(f"{op.name} changed its result count")
        if len(values) != len(pattern.outputs) or set(values) != set(pattern.outputs):
            raise ValueError("instrument leaves live values outside its output boundary")
        return tuple(values[ref] for ref in pattern.outputs)


def project_instrument(rule: Rule, source: ModuleOp, target: ModuleOp, encoding: Encoding) -> InstrumentRule:
    """Normalize a local quantum obligation and take helper bodies from the target IR."""
    width = encoding.physical_qubits
    bit = "!qstack.bit"
    logical: Circuit | Preparation | None = None
    if rule.kind == "allocation":
        if encoding.is_identity or not _single_operation(rule.source, "qstack.alloc", (), (QUBIT,)):
            raise ValueError("allocation must replace a single logical allocation under an encoding")
        inputs, output_count = 0, width
    elif rule.kind == "measurement":
        if encoding.is_identity or not _single_operation(rule.source, "qstack.measure", (QUBIT,), (bit,)):
            raise ValueError("measurement must replace one logical measurement under an encoding")
        inputs, output_count = width, 1
    elif rule.kind == "preparation":
        # The target prepares the source's state on fresh qubits, with nothing encoded.
        logical = _prepared_state(rule.source)
        if not encoding.is_identity or logical is None:
            raise ValueError("preparation must replace one preparation under the identity encoding")
        inputs, output_count = 0, len(logical.wires)
    else:
        # A gate-only source; an empty one is a claim against the identity.
        logical = pattern_circuit(rule.source)
        if not logical.width:
            raise ValueError("fixup requires at least one logical qubit")
        inputs = output_count = width * logical.width

    if rule.callee is not None or rule.target.inputs != (QUBIT,) * inputs:
        raise ValueError(f"{rule.kind} has the wrong target input boundary")
    if rule.case_tags and rule.kind != "fixup":
        raise ValueError("only a fixup tags the cases of a select")
    projector = _Projector(source, target, inputs, rule.kind, rule.case_tags)
    outputs = projector.emit(rule.target, tuple(range(inputs)))
    if len(outputs) != output_count:
        raise ValueError(f"{rule.kind} has the wrong target output boundary")
    if rule.kind == "allocation" and projector.width != width:
        raise ValueError("allocation must prepare exactly one encoded bundle")
    if rule.kind == "measurement":
        decoder = projector.decoder
        if (
            outputs != (-1,)
            or decoder is None
            or set(decoder.outcomes) != set(range(width))
            or len(decoder.outcomes) != width
        ):
            raise ValueError("measurement must decode all physical results into one bit")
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


def _branches(selection: Selection) -> Iterator[tuple[int, ...]]:
    """Every value of the select's bits, in order."""
    if len(selection.outcomes) > _MAX_ENUMERATED_BITS:
        raise UnsupportedInstrument(
            f"a select on {len(selection.outcomes)} bits has too many values to list; give it a default case"
        )
    return product((0, 1), repeat=len(selection.outcomes))


def noiseless_claims(selection: Selection, branch: tuple[int, ...]) -> tuple[str, ...]:
    """The cases whose outcome tags claim ``branch``, with no error assumed."""
    return tuple(
        label
        for label, case in selection.cases.items()
        if case.fixes is None and case.outcomes and all(branch[bit] == value for bit, value in case.outcomes)
    )


def default_branches(selection: Selection) -> tuple[tuple[int, ...], ...] | None:
    """The branches a default case covers, or ``None`` for all of them.

    A default covers the branches no other case claims.  An error-tagged case
    claims no noiseless branch, so with no outcome tags a default covers them
    all, which needs no list.
    """
    if not any(case.fixes is None and case.outcomes for case in selection.cases.values()):
        return None
    return tuple(branch for branch in _branches(selection) if not noiseless_claims(selection, branch))


def uncovered_branch(selection: Selection) -> tuple[int, ...] | None:
    """A value of the select's bits that no case claims without noise, if there is one.

    Coverage is read from the tags alone: a default covers whatever is left,
    and without one, the outcome tags must cover every value.
    """
    if any(case.is_default for case in selection.cases.values()):
        return None
    return next((branch for branch in _branches(selection) if not noiseless_claims(selection, branch)), None)


def selector_table(selection: Selection) -> dict[str, str] | None:
    """What the selector must return, read off the case tags, or ``None`` when tags cannot say yet.

    On each value of its bits, the selector must return the case whose tag
    claims that branch, or the default when no tag does.  A value two cases
    claim gets no row.  Error tags are about errors, which the selector never
    sees; their claims need the syndrome each error produces, so a select
    with an error-tagged case gets no table.
    """
    if any(case.fixes is not None for case in selection.cases.values()):
        return None
    if len(selection.outcomes) > _MAX_ENUMERATED_BITS:
        return None
    defaults = tuple(label for label, case in selection.cases.items() if case.is_default)
    rows = {}
    for branch in _branches(selection):
        claims = noiseless_claims(selection, branch) or defaults
        if len(claims) == 1:
            rows["".join(map(str, branch))] = claims[0]
    return rows


def _fix_outcomes(
    operations: tuple[Gate | Preparation | Measurement | Selection, ...],
    selection: Selection,
    values: dict[int, int],
) -> tuple[Gate | Preparation | Measurement | Selection, ...]:
    """Fix the measurements behind the given select bits to the given values."""
    fixed = {selection.outcomes[bit]: value for bit, value in values.items()}
    result = []
    count = 0
    for op in operations:
        if isinstance(op, Measurement):
            if count in fixed:
                op = replace(op, outcome=fixed[count])
            count += 1
        result.append(op)
    return tuple(result)


_PAULI_MATRICES = {
    "X": (((0.0, 0.0), (1.0, 0.0)), ((1.0, 0.0), (0.0, 0.0))),
    "Y": (((0.0, 0.0), (0.0, -1.0)), ((0.0, 1.0), (0.0, 0.0))),
    "Z": (((1.0, 0.0), (0.0, 0.0)), ((0.0, 0.0), (-1.0, 0.0))),
}


def _error(pauli: str, wire: int) -> Gate:
    """Return the Pauli error a tagged case claims to fix, as a gate on ``wire``."""
    return Gate(f"qstack.error_{pauli.lower()}", (wire,), (), _PAULI_MATRICES[pauli])


def case_instruments(
    rule: InstrumentRule,
) -> tuple[Selection, tuple[tuple[str, tuple[InstrumentRule, ...]], ...]]:
    """Inline each case of a fixup's select under its tag, giving select-free instruments.

    The selector is opaque, so each case is checked on its own, under what its
    tag assumes about its branch.  An error tag puts that error on its wire
    immediately before the case.  An outcome tag fixes the measurements behind
    the select bits it names.  A default covers the branches no other case
    claims: all of them, as one instrument, when no case has outcome tags, and
    otherwise one instrument per unclaimed value of the select's bits, which
    may be none.  A backend checks each instrument on its own and never sees a
    select.
    """
    positions = [index for index, op in enumerate(rule.target.operations) if isinstance(op, Selection)]
    if len(positions) != 1:
        raise UnsupportedInstrument("a fixup must select exactly once; give each select its own claim")
    (position,) = positions
    selection = rule.target.operations[position]
    assert isinstance(selection, Selection)
    before, after = rule.target.operations[:position], rule.target.operations[position + 1 :]
    defaults = None
    result = []
    for label, case in sorted(selection.cases.items()):
        if case.is_default:
            if defaults is None:
                defaults = default_branches(selection)
            fixings = [{}] if defaults is None else [dict(enumerate(branch)) for branch in defaults]
        else:
            fixings = [dict(case.outcomes)]
        inlined = [] if case.fixes is None else [_error(case.fixes[1], selection.wires[case.fixes[0]])]
        inlined.extend(
            replace(gate, wires=tuple(selection.wires[wire] for wire in gate.wires)) for gate in case.circuit.gates
        )
        instruments = []
        for fixing in fixings:
            operations = (*_fix_outcomes(before, selection, fixing), *inlined, *after)
            instruments.append(replace(rule, target=replace(rule.target, operations=operations)))
        result.append((label, tuple(instruments)))
    return selection, tuple(result)
