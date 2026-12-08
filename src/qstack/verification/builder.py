"""Build a single-step witness from checked pass replacements."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Mapping, Sequence

from xdsl.dialects.builtin import ModuleOp
from xdsl.ir import BlockArgument, OpResult, SSAValue

from qstack.dialect.core import CallOp, KernelOp, SelectOp
from qstack.encoding import Encoding
from qstack.verification.model import CaseTag, Claim, Edge, KernelBoundary, Rule, ValueRef, Witness
from qstack.verification.patterns import canonical_order
from qstack.verification.rules import rule_id
from qstack.verification.witness_check import _KernelSide, _pattern_at, _callback_sources, _pattern_sources

if TYPE_CHECKING:
    from qstack.passes.contracts import Replacement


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


def _canonical_tags(replacement: Replacement, raw) -> tuple[CaseTag, ...]:
    """Renumber a replacement's tags from its selects' order to their order in the rule's target pattern.

    A pass numbers its selects in the order of its target operations, which
    is the fragment's block order and so the order of ``raw``.  The rule's
    pattern is canonical, which may order independent selects differently.
    """
    order = canonical_order(raw)
    positions = [index for index, op in enumerate(replacement.target_operations) if isinstance(op, SelectOp)]
    ranks = {position: rank for rank, position in enumerate(sorted(positions, key=lambda index: order[index]))}
    renumbered = []
    for tag in replacement.case_tags:
        if not 0 <= tag.select < len(positions):
            raise ValueError(f"case tag names select {tag.select}, but the replacement has {len(positions)}")
        renumbered.append(replace(tag, select=ranks[positions[tag.select]]))
    return tuple(sorted(renumbered, key=lambda tag: (tag.select, tag.label, tag.outcomes)))


def witness_from_replacements(
    source: ModuleOp,
    target: ModuleOp,
    replacements: Mapping[str, Sequence[Replacement]],
    *,
    encoding: Encoding,
) -> Witness:
    """Normalize checked replacement records into reusable rules and a claim graph.

    Each rule takes the kind its replacement names; the builder never guesses
    a kind from the shape of the replacement.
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
            inputs = tuple(
                edge(old, (new,) if isinstance(new, SSAValue) else new.qubits) for old, new in replacement.inputs
            )
            outputs = tuple(
                edge(old, (new,) if isinstance(new, SSAValue) else new.qubits) for old, new in replacement.outputs
            )
            provisional = Claim(node_id, kernel_name, "", source_ops, target_ops, inputs, outputs)
            old_pattern = _pattern_at(provisional, old_side, local_edges, "source", source_hosts)
            new_pattern = _pattern_at(provisional, new_side, local_edges, "target", target_hosts)
            kind = replacement.kind
            source_op = replacement.source_operations[0] if len(source_ops) == 1 else None
            # An inline rule names the callee whose body it copies.
            callee = (
                source_op.callee.root_reference.data if kind == "inline" and isinstance(source_op, CallOp) else None
            )
            raw = _pattern_at(provisional, new_side, local_edges, "target", target_hosts, canonical=False)
            case_tags = _canonical_tags(replacement, raw)
            rule = Rule("", old_pattern, new_pattern, kind, callee, case_tags, replacement.decoder_premise)
            if rule not in all_rules:
                all_rules[rule] = replace(rule, id=rule_id(rule, source, target, encoding))
            all_claims.append(replace(provisional, rule=all_rules[rule].id))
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
    )
