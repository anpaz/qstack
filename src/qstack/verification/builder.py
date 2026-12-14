"""Build a single-step witness from checked pass replacements."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Mapping, Sequence

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import BlockArgument, OpResult, SSAValue

from qstack.dialect.core import CallOp, KernelOp, SelectOp
from qstack.encoding import Encoding
from qstack.verification.model import CaseTag, Claim, Edge, KernelBoundary, Rule, ValueRef, Witness
from qstack.verification.patterns import extract_pattern, site_form
from qstack.verification.rules import rule_id
from qstack.verification.witness_check import _KernelSide, _callback_sources, _pattern_sources

if TYPE_CHECKING:
    from qstack.passes.contracts import QubitGroup, Replacement

CHECK_REUSED_RULES = False
"""Derive the rule of every replacement, even one whose rule is reused, and fail if the two differ.

The builder reuses a rule when a replacement's site forms, kind, tags and
premise match an earlier replacement's. The tests turn this on to compare
the reused rule with the one derived from the replacement.
"""


def _kernels(module: ModuleOp) -> dict[str, KernelOp]:
    return {op.sym_name.data: op for op in module.body.ops if isinstance(op, KernelOp)}


def _ref(value: SSAValue, side: _KernelSide) -> ValueRef:
    block = side.kernel.body.block
    if isinstance(value, BlockArgument):
        if value.owner is not block:
            raise ValueError("replacement references an argument from another kernel")
        return ValueRef("arg", value.index)
    if isinstance(value, OpResult):
        try:
            index = side.op_index[value.owner]
        except KeyError as exc:
            raise ValueError("replacement references a result from another kernel") from exc
        return ValueRef("result", index, value.index)
    raise TypeError("replacement references an unsupported SSA value")


def _case_tags(replacement: Replacement) -> tuple[CaseTag, ...]:
    """A replacement's tags, in the order of the selects they name.

    A pass numbers its selects in the order of its target operations, which
    is the fragment's block order and so the order of the rule's target pattern.
    """
    selects = sum(isinstance(op, SelectOp) for op in replacement.target_operations)
    for tag in replacement.case_tags:
        if not 0 <= tag.select < selects:
            raise ValueError(f"case tag names select {tag.select}, but the replacement has {selects}")
    return tuple(sorted(replacement.case_tags, key=lambda tag: (tag.select, tag.label, tag.outcomes)))


def _flat(value: SSAValue | QubitGroup) -> tuple[SSAValue, ...]:
    return (value,) if isinstance(value, SSAValue) else value.qubits


def _sites(replacement: Replacement) -> tuple[tuple, tuple]:
    """A replacement's operations and boundary values on each side, in the order its claim's edges list them.

    They come from the replacement itself, not back from the claim's
    positions: the builder trusts the pass that made it, and the verifier
    checks the boundary from the positions.
    """
    return (
        (
            replacement.source_operations,
            tuple(old for old, _ in replacement.inputs),
            tuple(old for old, _ in replacement.outputs),
        ),
        (
            replacement.target_operations,
            tuple(value for _, new in replacement.inputs for value in _flat(new)),
            tuple(value for _, new in replacement.outputs for value in _flat(new)),
        ),
    )


def witness_from_replacements(
    source: ModuleOp,
    target: ModuleOp,
    replacements: Mapping[str, Sequence[Replacement]],
    snapshot_hashes: tuple[str, str] | None = None,
    *,
    encoding: Encoding,
) -> Witness:
    """Normalize checked replacement records into reusable rules and a claim graph.

    Each rule takes the kind its replacement names; the builder never guesses
    a kind from the shape of the replacement. It reuses a rule when a
    replacement's site forms (:func:`site_form`), kind, tags and premise
    match an earlier replacement's.

    Supply the step's source and target hashes to reuse the artifact binding.
    """
    source_kernels, target_kernels = _kernels(source), _kernels(target)
    if not source_kernels.keys() <= target_kernels.keys() or replacements.keys() != source_kernels.keys():
        raise ValueError("replacement records must pair every source kernel with a target kernel")
    introduced_kernels = tuple(name for name in target_kernels if name not in source_kernels)

    all_claims: list[Claim] = []
    source_hosts, target_hosts = _callback_sources(source), _pattern_sources(source, target)
    all_edges: list[Edge] = []
    all_boundaries: list[KernelBoundary] = []
    all_rules: dict[Rule, Rule] = {}

    def derive(replacement: Replacement, sites: tuple) -> Rule:
        old_site, new_site = sites
        old_pattern = extract_pattern(*old_site, source_hosts)
        kind = replacement.kind
        if (
            kind == "identity"
            and len(replacement.source_operations) == len(replacement.target_operations) == 1
            and not replacement.case_tags
            and replacement.decoder_premise is None
        ):
            # A copy: its target is its source, so the rule's target pattern is its source pattern.
            rule = Rule("", old_pattern, old_pattern, kind)
        else:
            new_pattern = extract_pattern(*new_site, target_hosts)
            source_op = replacement.source_operations[0] if len(replacement.source_operations) == 1 else None
            # An inline rule names the callee whose body it copies.
            callee = (
                source_op.callee.root_reference.data if kind == "inline" and isinstance(source_op, CallOp) else None
            )
            case_tags = _case_tags(replacement)
            rule = Rule("", old_pattern, new_pattern, kind, callee, case_tags, replacement.decoder_premise)
        if rule not in all_rules:
            all_rules[rule] = replace(rule, id=rule_id(rule, source, target, encoding))
        return all_rules[rule]

    # The rule of each replacement already derived, by its kind, site forms, tags and premise.
    rule_by_form: dict[tuple, Rule] = {}

    def rule_for(node_id: str, replacement: Replacement) -> Rule:
        sites = _sites(replacement)
        forms = (site_form(*sites[0], source_hosts), site_form(*sites[1], target_hosts))
        key = None if None in forms else (replacement.kind, *forms, replacement.case_tags, replacement.decoder_premise)
        known = rule_by_form.get(key) if key is not None else None
        if known is not None and not CHECK_REUSED_RULES:
            return known
        derived = derive(replacement, sites)
        if known is not None and derived.id != known.id:
            raise AssertionError(f"{node_id}: sites with an earlier replacement's forms give another rule")
        if key is not None:
            rule_by_form.setdefault(key, derived)
        return derived

    for kernel_name in source_kernels:
        old_kernel, new_kernel = source_kernels[kernel_name], target_kernels[kernel_name]
        old_side, new_side = _KernelSide(old_kernel), _KernelSide(new_kernel)
        edges_by_pair: dict[tuple[ValueRef, tuple[ValueRef, ...]], str] = {}
        local_edges: dict[str, Edge] = {}

        def edge(source_value: SSAValue, bundle: tuple[SSAValue, ...]) -> str:
            key = (_ref(source_value, old_side), tuple(_ref(value, new_side) for value in bundle))
            if key not in edges_by_pair:
                edge_id = f"{kernel_name}:e{len(edges_by_pair)}"
                edges_by_pair[key] = edge_id
                local_edges[edge_id] = Edge(edge_id, kernel_name, (key[0],), key[1])
            return edges_by_pair[key]

        old_args = tuple(old_kernel.body.block.args)
        target_args = tuple(new_kernel.body.block.args)
        if tuple(arg.type for arg in target_args) != encoding.map_types(tuple(arg.type for arg in old_args)):
            raise ValueError(f"@{kernel_name}: target arguments disagree with the encoding")
        borrowed = []
        offset = 0
        for old in old_args:
            width = len(encoding.map_types((old.type,)))
            borrowed.append(edge(old, target_args[offset : offset + width]))
            offset += width
        all_boundaries.append(KernelBoundary(kernel_name, tuple(borrowed)))

        for ordinal, replacement in enumerate(replacements[kernel_name]):
            node_id = f"{kernel_name}:n{ordinal}"
            source_ops = tuple(old_side.op_index[op] for op in replacement.source_operations)
            target_ops = tuple(new_side.op_index[op] for op in replacement.target_operations)
            inputs = tuple(edge(old, _flat(new)) for old, new in replacement.inputs)
            outputs = tuple(edge(old, _flat(new)) for old, new in replacement.outputs)
            rule = rule_for(node_id, replacement)
            all_claims.append(Claim(node_id, kernel_name, rule.id, source_ops, target_ops, inputs, outputs))
        all_edges.extend(local_edges.values())

    return Witness.bind(
        source,
        target,
        encoding=encoding,
        rules=tuple(all_rules.values()),
        claims=tuple(all_claims),
        edges=tuple(all_edges),
        kernels=tuple(all_boundaries),
        introduced_kernels=introduced_kernels,
        snapshot_hashes=snapshot_hashes,
    )
