"""Check each reusable rule independently of its occurrence sites."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from hashlib import sha256

from xdsl.context import Context
from xdsl.dialects.builtin import DenseArrayBase, ModuleOp, SymbolRefAttr, i32
from xdsl.irdl import AttrSizedOperandSegments
from xdsl.parser import Parser

from qstack.dialect.core import KernelOp
from qstack.dialect.qec import FactoryOp
from qstack.encoding import Encoding
from qstack.verification.instruments import UnsupportedInstrument, project_instrument
from qstack.verification.model import CircuitRule, InstrumentRule, Pattern, Rule, ValueRef
from qstack.verification.patterns import QUBIT, extract_pattern, has_qubits, pattern_circuit
from qstack.verification.plugins import RuleResult
from qstack.verification.witness_check import _callback_sources


def rule_id(
    rule: Rule,
    source: ModuleOp,
    target: ModuleOp,
    encoding: Encoding,
    *,
    projected: CircuitRule | InstrumentRule | None = None,
) -> str:
    """Identify the witness definition and any expanded fixup it asks a backend to check."""
    definition = {
        "kind": rule.kind,
        "callee": rule.callee,
        "source": asdict(rule.source),
        "target": asdict(rule.target),
    }
    if rule.case_tags:
        definition["case_tags"] = [asdict(tag) for tag in sorted(rule.case_tags, key=lambda tag: tag.label)]
    if not encoding.is_identity:
        definition["encoding"] = asdict(encoding)
    if rule.kind == "fixup":
        if projected is None:
            try:
                projected = project_instrument(rule, source, target, encoding)
            except (ValueError, KeyError):
                # The witness still records a definition that structural verification can reject.
                pass
        if projected is not None:
            instrument = asdict(projected)
            del instrument["id"]
            definition["instrument"] = instrument
    payload = json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "rule-" + sha256(payload.encode("utf-8")).hexdigest()


def _widen(pattern: Pattern, width: int) -> Pattern:
    (op,) = pattern.operations

    def expand(types: tuple[str, ...], *, arguments: bool):
        ports = {}
        expanded = []
        for index, typ in enumerate(types):
            count = width if typ == QUBIT else 1
            slots = range(len(expanded), len(expanded) + count)
            if arguments:
                ports[ValueRef("arg", index)] = tuple(ValueRef("arg", slot) for slot in slots)
            else:
                ports[ValueRef("result", 0, index)] = tuple(ValueRef("result", 0, slot) for slot in slots)
            expanded.extend([typ] * count)
        return tuple(expanded), ports

    inputs, args = expand(pattern.inputs, arguments=True)
    result_types, results = expand(op.result_types, arguments=False)
    operands = tuple(port for ref in op.operands for port in args[ref])
    ports = args | results
    outputs = tuple(port for ref in pattern.outputs for port in ports[ref])
    properties = op.properties
    if op.name == "qstack.select":
        segments = AttrSizedOperandSegments.attribute_name
        props = dict(properties)
        sizes = Parser(Context(), props[segments]).parse_attribute()
        assert isinstance(sizes, DenseArrayBase)
        bit_count, _ = sizes.get_values()
        props[segments] = str(DenseArrayBase.from_list(i32, [bit_count, len(operands) - bit_count]))
        properties = tuple(sorted(props.items()))
    return Pattern(
        inputs,
        (replace(op, operands=operands, result_types=result_types, properties=properties),),
        outputs,
    )


def _is_preparation(pattern: Pattern) -> bool:
    """Whether a pattern is one preparation: an operation with a state and no operands."""
    return (
        len(pattern.operations) == 1 and pattern.operations[0].gate is not None and not pattern.operations[0].operands
    )


def _encoded_preparation(rule: Rule, encoding: Encoding) -> RuleResult:
    """Check that a preparation became the encoded state it names, under the step's encoding.

    ``qec.factory`` prepares the encoding of the state its named
    preparation prepares, so the rule holds when the target names the source
    preparation, spells out the step's encoding, and returns one bundle per
    logical result, in order.
    """
    (old,) = rule.source.operations
    if (
        encoding.is_identity
        or rule.callee is not None
        or old.properties
        or any(typ != QUBIT for typ in old.result_types)
        or len(rule.target.operations) != 1
    ):
        return RuleResult(rule.id, "structural", "REFUTED", "widening requires one preparation under an encoding")
    new = rule.target.operations[0]
    encoded = FactoryOp(old.name, encoding, len(old.result_types))
    properties = tuple((name, str(value)) for name, value in sorted(encoded.properties.items()))
    widened = _widen(rule.source, encoding.physical_qubits)
    (op,) = widened.operations
    expected = replace(widened, operations=(replace(op, name=encoded.name, properties=properties, gate=new.gate),))
    if new.gate is None or rule.target != expected:
        return RuleResult(
            rule.id, "structural", "REFUTED", "widening does not encode the preparation under the step's encoding"
        )
    return RuleResult(rule.id, "structural", "VERIFIED", "preparation encoded under the step's encoding")


def _circuit_rule(rule: Rule, encoding: Encoding) -> CircuitRule | RuleResult:
    """Project a unitary rule to the circuit pair a backend checks.

    A boundary that reorders its wires becomes swap gates in the circuit, so
    an empty source that permutes its inputs is checked as that permutation.
    """
    try:
        old, new = pattern_circuit(rule.source), pattern_circuit(rule.target)
        if new.width != old.width * encoding.physical_qubits:
            raise ValueError("gate boundary disagrees with the declared encoding width")
        return CircuitRule(rule.id, old, new, encoding)
    except ValueError as exc:
        return RuleResult(rule.id, "structural", "REFUTED", str(exc))


def check_structural_rule(
    rule: Rule,
    source: ModuleOp,
    target: ModuleOp,
    encoding: Encoding,
) -> RuleResult | CircuitRule | InstrumentRule:
    """Check syntactic rules and project semantic rules for a backend."""

    def verdict(status, detail):
        return RuleResult(rule.id, "structural", status, detail)

    if rule.case_tags and rule.kind != "fixup":
        return verdict("REFUTED", "only a fixup rule tags the cases of a select")
    if rule.kind == "identity":
        if rule.callee is not None or rule.source != rule.target or len(rule.source.operations) != 1:
            return verdict("REFUTED", "identity rule must pair the same single operation")
        if not encoding.is_identity and has_qubits(rule.source):
            return verdict(
                "REFUTED", "a qubit operation under a nonidentity encoding requires a semantic rule or widening"
            )
        return verdict("VERIFIED", "identical operation graphs")
    if rule.kind == "gate":
        if rule.callee is not None or not rule.source.operations:
            return verdict("REFUTED", "gate rule requires a nonempty source and no callee")
        return _circuit_rule(rule, encoding)
    if rule.kind == "identity_insertion":
        if rule.callee is not None or rule.source.operations:
            return verdict("REFUTED", "identity insertion requires an empty source and no callee")
        return _circuit_rule(rule, encoding)
    if rule.kind == "unsupported":
        return verdict("UNSUPPORTED", "no rule verifier supports this rewrite shape")
    if rule.kind in ("allocation", "measurement", "preparation", "fixup"):
        try:
            return project_instrument(rule, source, target, encoding)
        except UnsupportedInstrument as exc:
            return verdict("UNSUPPORTED", str(exc))
        except (ValueError, KeyError) as exc:
            return verdict("REFUTED", str(exc))
    if rule.kind == "widening" and _is_preparation(rule.source):
        return _encoded_preparation(rule, encoding)
    if rule.kind == "widening":
        if (
            encoding.is_identity
            or rule.callee is not None
            or len(rule.source.operations) != 1
            or len(rule.target.operations) != 1
            or rule.source.operations[0].name not in ("qstack.call", "qstack.select", "qstack.return")
        ):
            return verdict("REFUTED", "widening requires one call, select, or return under an encoding")
        # A callee's new callbacks are not on the target pattern, so its hosts are the source's.
        if _widen(rule.source, encoding.physical_qubits) != rule.target:
            return verdict("REFUTED", "widening does not preserve the operation and ordered ports")
        return verdict("VERIFIED", "operation preserved with ordered qubit bundles")
    if rule.kind == "inline":
        if not encoding.is_identity:
            return verdict("REFUTED", "an inline rule requires the identity encoding")
        kernels = {op.sym_name.data: op for op in source.body.ops if isinstance(op, KernelOp)}
        callee = kernels.get(rule.callee)
        if callee is None or len(rule.source.operations) != 1:
            return verdict("REFUTED", "inline rule must name a source callee and replace one call")
        call = rule.source.operations[0]
        if (
            call.name != "qstack.call"
            or dict(call.properties).get("callee") != str(SymbolRefAttr(rule.callee))
            or rule.source.inputs != tuple(str(typ) for typ in callee.input_types)
            or call.operands != tuple(ValueRef("arg", i) for i in range(len(callee.input_types)))
            or call.result_types != tuple(str(typ) for typ in callee.declared_result_types)
            or rule.source.outputs != tuple(ValueRef("result", 0, i) for i in range(len(call.result_types)))
        ):
            return verdict("REFUTED", "inline source does not match the callee's call interface")
        body = tuple(callee.body.block.ops)
        expected = extract_pattern(body[:-1], callee.body.block.args, body[-1].operands, _callback_sources(source))
        if rule.target != expected:
            return verdict("REFUTED", "inline target is not an exact copy of the source callee")
        return verdict("VERIFIED", "exact source-callee graph substitution")
    return verdict("UNSUPPORTED", f"unknown rule kind {rule.kind!r}")
