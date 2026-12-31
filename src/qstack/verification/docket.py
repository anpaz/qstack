"""Export an interactive, offline report for a saved compilation witness."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import defaultdict
from html import escape
from importlib.resources import files
from pathlib import Path
from string import Template
from typing import Sequence

from xdsl.context import Context
from xdsl.dialects.builtin import DictionaryAttr, ModuleOp, SymbolRefAttr
from xdsl.parser import Parser
from xdsl.utils.exceptions import ParseError

from qstack.compilation import (
    CompilationResult,
    load_artifact,
    module_text,
    parse_module,
)
from qstack.dialect.core import BitType, CallOp, KernelOp, SelectOp
from qstack.verification.model import Claim, KernelBoundary, Pattern, PatternOp, Rule, ValueRef, Witness
from qstack.verification.patterns import QUBIT, extract_pattern
from qstack.verification.plugins import RuleResult
from qstack.verification.verifier import VerificationReport, _own_report
from qstack.verification.witness_check import KernelResult, _callback_sources, _host_sequence, _kernels

BIT = str(BitType())
_DEFAULT_OUTPUT = "docket.html"
_RULE_MARKS = {"VERIFIED": "✓", "REFUTED": "×", "UNSUPPORTED": "?", "NOT_CHECKED": "○"}


class _Graph:
    def __init__(self, *, direction: str = "LR") -> None:
        self.lines = [
            f'graph [rankdir={direction}, bgcolor="transparent", pad=0.15, nodesep=0.26]',
            'node [shape=box, style="rounded,filled", fontname="sans-serif", fontsize=12]',
            'edge [fontname="sans-serif", fontsize=10, arrowsize=0.65]',
        ]

    def node(self, identifier: str, label: str, **attributes: str) -> None:
        self._add(identifier, label=label, **attributes)

    def host(self, identifier: str, label: str) -> None:
        self.node(identifier, label, style="dashed,filled", **{"class": "host"})

    def edge(self, source: str, target: str, label: str, kind: str, **attributes: str) -> None:
        if kind == "bit":
            # Two parallel lines around an unpainted one, as circuits draw classical wires.
            attributes |= {"color": "black:invis:black", "arrowsize": "0.95"}
        elif kind == "qubit":
            attributes["penwidth"] = "1.7"
        self._add(f"{source} -> {target}", label=label, **{"class": kind}, **attributes)

    def _add(self, expression: str, **attributes: str) -> None:
        props = ", ".join(f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in attributes.items())
        self.lines.append(f"{expression} [{props}]")

    def to_dot(self, identifier: str) -> str:
        return "\n".join(["digraph {", f"graph [id={json.dumps(identifier)}]", *self.lines, "}"])


def _render_graphs(dot: str, graphs: dict[str, _Graph]) -> dict[str, str]:
    if not graphs:
        return {}
    result = subprocess.run(
        [dot, "-Tsvg"],
        input="\n".join(graph.to_dot(identifier) for identifier, graph in graphs.items()),
        capture_output=True,
        encoding="utf-8",
    )
    if result.returncode:
        raise ValueError(f"Graphviz could not draw the Docket diagrams: {result.stderr.strip()}")
    # Graphviz emits a complete SVG document for each input graph, in order.
    svgs = re.findall(r"<svg\b.*?</svg>", result.stdout, re.DOTALL)
    if len(svgs) != len(graphs):
        raise ValueError(f"Graphviz rendered {len(svgs)} of {len(graphs)} Docket diagrams")
    # Keep the graph IDs stable when Graphviz prefixes them with a page number.
    return {
        identifier: re.sub(r'<g id="page\d+,\d+_', '<g id="', svg, count=1)
        for identifier, svg in zip(graphs, svgs, strict=True)
    }


def _wire_label(typ: str, width: int = 1) -> tuple[str, str]:
    if typ == QUBIT:
        return ("q" if width == 1 else f"q ×{width}"), "qubit"
    if typ == BIT:
        return "bit", "bit"
    return typ, "other"


def _symbol(value: object) -> str | None:
    return value.root_reference.data if isinstance(value, SymbolRefAttr) else None


def _called_kernels(op: PatternOp) -> dict[str, str]:
    """The kernels a call or select leads to, by case label, or by ``""`` for a call."""
    name = {"qstack.call": "callee", "qstack.select": "cases"}.get(op.name)
    text = dict(op.properties).get(name) if name else None
    if text is None:
        return {}
    try:
        value = Parser(Context(), text).parse_attribute()
    except ParseError:
        # A refuted witness may record anything here; draw it without links.
        return {}
    targets = value.data if isinstance(value, DictionaryAttr) else {"": value}
    return {label: symbol for label, target in targets.items() if (symbol := _symbol(target)) is not None}


def _kernel_ref(name: str, kernel_links: dict[str, str]) -> str:
    label = f"<code>@{escape(name)}</code>"
    return f'<a href="#{kernel_links[name]}">{label}</a>' if name in kernel_links else label


def _select_targets(pattern: Pattern, kernel_links: dict[str, str]) -> str:
    """The kernel each case of a pattern's selects leads to; a select's box can hold only one link."""
    rows = []
    for op in pattern.operations:
        if op.name != "qstack.select" or not (cases := _called_kernels(op)):
            continue
        targets = "".join(
            f"<li><code>{escape(label)}</code> → {_kernel_ref(kernel, kernel_links)}</li>"
            for label, kernel in cases.items()
        )
        callee = escape(dict(op.properties).get("callee", ""))
        rows.append(f'<li>select <code>{callee}</code><ul class="sites">{targets}</ul></li>')
    return f'<h4>Select targets</h4><ul class="sites">{"".join(rows)}</ul>' if rows else ""


def _circuit(title: str, svg: str, pattern: Pattern, kernel_links: dict[str, str]) -> str:
    return (
        f'<section><h3>{title}</h3><div class="graph-frame" role="region" '
        f'aria-label="{title}" tabindex="0">{svg}</div>{_select_targets(pattern, kernel_links)}</section>'
    )


def _circuit_view(circuits: str) -> str:
    return f"""<div class="pattern-view">
    <div class="patterns">{circuits}</div>
    <button type="button" class="expand-patterns" aria-haspopup="dialog">Expand circuits</button>
  </div>"""


def _kernel_pattern(kernel: KernelOp, sources: dict[str, set[str]]) -> Pattern | None:
    """A kernel's whole body as a pattern, or ``None`` if some of its operations never reach its return."""
    block = kernel.body.block
    try:
        return extract_pattern(tuple(block.ops), block.args, (), sources)
    except ValueError:
        return None


def _pattern_graph(pattern: Pattern, kernel_links: dict[str, str]) -> _Graph:
    graph = _Graph()
    values: dict[ValueRef, tuple[str, str]] = {}
    for i, typ in enumerate(pattern.inputs):
        graph.node(f"arg{i}", f"in {i}", shape="oval")
        values[ValueRef("arg", i)] = f"arg{i}", typ
    last_host: dict[str, str] = {}
    for i, op in enumerate(pattern.operations):
        is_select = op.name == "qstack.select"
        properties = [
            f"{name} = {value}"
            for name, value in op.properties
            if name != "operand_segment_sizes" and (not is_select or name == "callee")
        ]
        callee = _called_kernels(op).get("") if op.name == "qstack.call" else None
        attrs = {"href": f"#{kernel_links[callee]}"} if callee in kernel_links else {}
        graph.node(f"op{i}", "\n".join([op.name.removeprefix("qstack."), *properties]), **attrs)
        for slot, typ in enumerate(op.result_types):
            values[ValueRef("result", i, slot)] = f"op{i}", typ
        for host in dict.fromkeys(op.hosts):
            label = _host_label(host)
            if host not in last_host:
                last_host[host] = f"host{len(last_host)}"
                graph.host(last_host[host], label)
            graph.edge(last_host[host], f"op{i}", label, "host")
            last_host[host] = f"op{i}"

    def connect(ref: ValueRef, target: str, port: int) -> None:
        if ref not in values:
            node = f"missing{len(values)}"
            graph.node(node, f"Invalid value {ref.kind} {ref.index}.{ref.slot}")
            values[ref] = node, ""
        producer, typ = values[ref]
        label, kind = _wire_label(typ)
        graph.edge(producer, target, label, kind, tooltip=f"{ref.kind} {ref.index}.{ref.slot} → port {port}")

    for i, op in enumerate(pattern.operations):
        for port, operand in enumerate(op.operands):
            connect(operand, f"op{i}", port)
    for i, ref in enumerate(pattern.outputs):
        graph.node(f"out{i}", f"out {i}", shape="oval")
        connect(ref, f"out{i}", i)
    if not values and not pattern.operations:
        graph.node("empty", "Empty pattern", shape="plaintext")
    return graph


def _host_label(host: str) -> str:
    return f"host {host}" if host else "host"


def _host_tracks(
    module: ModuleOp | None,
    claims_by_kernel: dict[str, list[Claim]],
    rules: dict[str, Rule],
    projection: str,
) -> dict[str, dict[str, tuple[str, ...]]]:
    if module is None:
        return {}
    sources = _callback_sources(module)
    tracks = {}
    for name, kernel in _kernels(module).items():
        claims = claims_by_kernel.get(name, [])
        if any(claim.rule not in rules for claim in claims):
            continue
        sites = [(index, claim) for claim in claims for index in getattr(claim, f"{projection}_ops")]
        coverage = dict(sites)
        if len(coverage) == len(sites) and coverage.keys() == set(range(len(tuple(kernel.body.block.ops)))):
            tracks[name] = _host_sequence(
                kernel,
                coverage,
                rules,
                sources,
                source_side=projection == "source",
            )
    return tracks


def _operations(pattern: Pattern) -> str:
    names = []
    for op in pattern.operations[:4]:
        name = op.name.rsplit(".", 1)[-1]
        if op.name in ("qstack.select", "qstack.call"):
            callee = dict(op.properties).get("callee")
            if callee:
                name = f"{name} {callee}"
        names.append(name)
    if len(pattern.operations) > len(names):
        names.append(f"+{len(pattern.operations) - len(names)} more")
    return " · ".join(names) or "∅"


def _rule_name(rule: Rule) -> str:
    source, target = _operations(rule.source), _operations(rule.target)
    return source if rule.kind == "identity" and rule.source == rule.target else f"{source} → {target}"


def _claim_graph(
    boundary: KernelBoundary,
    claims: list[Claim],
    witness: Witness,
    rules: dict[str, Rule],
    rule_links: dict[str, str],
    source_hosts: dict[str, tuple[str, ...]],
    target_hosts: dict[str, tuple[str, ...]],
    *,
    rule_statuses: dict[str, str | None],
) -> _Graph:
    graph = _Graph(direction="TB")
    producers: dict[str, list[tuple[str, str]]] = defaultdict(list)
    consumers: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    widths = {edge.id: len(edge.target) for edge in witness.edges if edge.kernel == boundary.name}
    nodes = {}
    for i, edge_id in enumerate(boundary.inputs):
        graph.node(f"arg{i}", f"in {i}", shape="oval")
        producers[edge_id].append((f"arg{i}", f"kernel input {i}"))
    for i, claim in enumerate(claims):
        rule = rules.get(claim.rule)
        node = f"claim{i}"
        nodes[claim.id] = node
        attrs = {"href": f"#{rule_links[claim.rule]}"} if claim.rule in rule_links else {}
        label = _rule_name(rule) if rule else claim.rule
        tooltip = f"{claim.id} · rule {claim.rule}"
        verdict = rule_statuses.get(claim.rule)
        if verdict is not None and verdict in _RULE_MARKS:
            label = f"{_RULE_MARKS[verdict]} {label}"
            tooltip += f" · {verdict.replace('_', ' ').lower()}"
            attrs["class"] = verdict.lower()
        graph.node(node, label, tooltip=tooltip, **attrs)
        for port, edge_id in enumerate(claim.outputs):
            producers[edge_id].append((node, f"output {port}"))
        for port, edge_id in enumerate(claim.inputs):
            typ = rule.source.inputs[port] if rule and port < len(rule.source.inputs) else ""
            consumers[edge_id].append((node, f"input {port}", typ))

    for i, edge_id in enumerate(dict.fromkeys((*widths, *producers, *consumers))):
        incoming, outgoing = producers[edge_id], consumers[edge_id]
        if not incoming:
            incoming = [(f"dangling_in{i}", "missing producer")]
            graph.node(incoming[0][0], f"{edge_id}\nmissing producer", shape="oval")
        if not outgoing:
            outgoing = [(f"dangling_out{i}", "missing consumer", "")]
            graph.node(outgoing[0][0], f"{edge_id}\nmissing consumer", shape="oval")
        for start, out_port in incoming:
            for end, in_port, typ in outgoing:
                label, kind = _wire_label(typ, widths.get(edge_id, 1))
                if edge_id not in widths:
                    label = "Undeclared edge"
                graph.edge(start, end, label, kind, tooltip=f"{edge_id} · {out_port} → {in_port}")

    for i, host in enumerate(dict.fromkeys((*source_hosts, *target_hosts))):
        label = _host_label(host)
        start = f"host{i}"
        graph.host(start, label)
        old = source_hosts.get(host, ())
        new = target_hosts.get(host, ())
        sequences = ((label, old),) if old == new else ((f"{label} · source", old), (f"{label} · target", new))
        for wire, sequence in sequences:
            chain = (start, *(nodes[claim] for claim in sequence))
            for before, after in zip(chain, chain[1:]):
                if before != after:
                    graph.edge(before, after, wire, "host")
    if not (boundary.inputs or claims or widths or source_hosts or target_hosts):
        graph.node("empty", "No claims", shape="plaintext")
    return graph


def _status(status: str | None) -> str:
    if status is None:
        return ""
    return f'<span class="status {escape(status.lower())}">{escape(status.replace("_", " "))}</span>'


def _rule_legend(verdicts: set[str | None]) -> str:
    entries = [
        f'<span class="{verdict.lower()}">{symbol} {verdict.replace("_", " ").capitalize()}</span>'
        for verdict, symbol in _RULE_MARKS.items()
        if verdict in verdicts
    ]
    return f'<p class="legend rule-legend"><strong>Rule verdicts</strong>{"".join(entries)}</p>' if entries else ""


def _navigation(label: str, entries: list[tuple[str, str, str]], extra: str = "") -> str:
    links = "".join(
        f'<a href="#{link}"><span>{escape(name)}</span>{annotation}</a>' for link, name, annotation in entries
    )
    content = links + extra or '<p class="muted">None recorded</p>'
    return f"<details open><summary>{label}</summary>{content}</details>"


def _introduced_kernel_list(
    names: tuple[str, ...],
    kernel_links: dict[str, str],
    results: dict[str, KernelResult],
    missing_status: str | None,
) -> str:
    if not names:
        return ""
    entries = "".join(
        f'<a href="#{kernel_links[name]}"><span>@{escape(name)}</span>'
        f"{_status(results[name].status if name in results else missing_status)}</a>"
        for name in names
    )
    return (
        f'<details class="introduced-kernels"><summary>Introduced kernels ({len(names)})</summary>'
        '<p class="muted">These kernels have no source counterpart.</p>'
        f"{entries}</details>"
    )


def _introduced_kernel_panel(
    name: str,
    pattern: Pattern | None,
    svg: str | None,
    result: KernelResult | None,
    users: list[str],
    kernel_links: dict[str, str],
    missing_status: str | None,
) -> str:
    if pattern is None or svg is None:
        circuit = '<p class="muted">The circuit of this kernel is not available.</p>'
    else:
        circuit = _circuit_view(_circuit("Circuit", svg, pattern, kernel_links))
    detail = f"<p>{escape(result.detail)}</p>" if result else ""
    used_by = f'<ul class="sites">{"".join(users)}</ul>' if users else '<p class="muted">None recorded</p>'
    return f"""
<section class="panel" id="{kernel_links[name]}" data-panel tabindex="-1">
  <div class="panel-heading"><h2>@{escape(name)}</h2>{_status(result.status if result else missing_status)}</div>
  <p class="muted">Introduced kernel · no source counterpart</p>
  {detail}
  {circuit}
  <h3>Used by</h3>
  {used_by}
</section>"""


def _kernel_users(
    module: ModuleOp | None,
    rules: Sequence[Rule],
    kernel_links: dict[str, str],
    rule_links: dict[str, str],
) -> dict[str, list[str]]:
    """For each kernel, the rules whose target and the target kernels whose body call or select it."""
    users: dict[str, dict[str, None]] = defaultdict(dict)
    for rule in rules:
        entry = f'<li>rule <a href="#{rule_links[rule.id]}">{escape(_rule_name(rule))}</a></li>'
        for op in rule.target.operations:
            for kernel in _called_kernels(op).values():
                users[kernel][entry] = None
    for name, body in _kernels(module).items() if module is not None else ():
        entry = f"<li>kernel {_kernel_ref(name, kernel_links)}</li>"
        for op in body.body.block.ops:
            if isinstance(op, CallOp):
                users[_symbol(op.callee)][entry] = None
            elif isinstance(op, SelectOp):
                for case in op.cases.data.values():
                    users[_symbol(case)][entry] = None
    return {kernel: list(entries) for kernel, entries in users.items()}


def _backend_label(name: str, version: str | None) -> str:
    return f"{name} {version}" if version else name


def _available_backends(report: VerificationReport | None) -> str:
    if report is None:
        return ""
    available = ", ".join(report.available_backends or ())
    return f'<p><strong>Available rule verifiers</strong> {escape(available or "Not recorded")}</p>'


def _mask(word: str) -> str:
    """A signed Z-type word as a mask over the decoder's bits: 1 where it has Z."""
    return escape(word[1:].translate(str.maketrans("IZ", "01")))


def _decoder_premise(logical_z: str, stabilizers: Sequence[str], context: str) -> str:
    """A decoder's premise in terms of its bits: the words become masks, and a ``-`` sign flips a parity."""
    parity = "the opposite of the parity" if logical_z.startswith("-") else "the parity"
    returns = f"Must return {parity} of its bits masked by <code>{_mask(logical_z)}</code>"
    if not stabilizers:
        return f"<p>{returns}, for every input.{context}</p>"
    if all(word.startswith("+") for word in stabilizers):
        condition = "for every input whose bits, masked by each of these, have even parity:"
        masks = "".join(f"<li><code>{_mask(word)}</code></li>" for word in stabilizers)
    else:
        condition = "for every input whose bits, masked by each of these, have the parity shown:"
        masks = "".join(
            f"<li><code>{_mask(word)}</code> {'odd' if word.startswith('-') else 'even'}</li>" for word in stabilizers
        )
    return (
        f'<p>{returns},<br>{condition}</p><ul class="sites">{masks}</ul>'
        f"<p>Inputs that fail this can only arise from noise; any result is allowed for them.{context}</p>"
    )


def _rule_panel(
    rule: Rule,
    report: RuleResult | None,
    sites: list[Claim],
    kernel_links: dict[str, str],
    svgs: dict[str, str],
    link: str,
    missing_status: str | None,
) -> tuple[str, list[tuple[str, str, str]]]:
    verdict = _status(report.status if report else missing_status)
    backend = ""
    obligation_entries = []
    if report and report.backend == "none":
        backend = f"<p>{escape(report.detail)}</p>"
    elif report:
        name = escape(_backend_label(report.backend, report.backend_version))
        backend = f"<p><strong>Verifier</strong> {name} · {escape(report.detail)}</p>"
    if report and report.attempts and len(report.attempts) > 1:
        attempts = "".join(
            f"<li>{escape(_backend_label(attempt.backend, attempt.backend_version))} "
            f"{_status(attempt.status)} · {escape(attempt.detail)}</li>"
            for attempt in report.attempts
        )
        backend += f'<details><summary>Backends tried</summary><ol class="sites">{attempts}</ol></details>'
    if report and report.obligations:
        for i, obligation in enumerate(report.obligations):
            obligation_link = f"{link}-obligation-{i}"
            kind = escape(obligation.kind)
            obligation_entries.append((obligation_link, f"@{obligation.symbol}", f'<span class="muted">{kind}</span>'))
            context = " The callback must preserve its context." if obligation.preserves_context else ""
            if obligation.logical_z is not None:
                body = _decoder_premise(obligation.logical_z, obligation.stabilizers, context)
            else:
                rows = "".join(
                    f"<li><code>{escape(bits)}</code> → <code>{escape(str(value))}</code></li>"
                    for bits, value in sorted(obligation.outcomes.items())
                )
                body = f'<p>Required {kind} outputs for the inputs its tags claim.{context}</p><ul class="sites">{rows}</ul>'
            backend += (
                f'<details class="classical-obligation" id="{obligation_link}">'
                f"<summary>Classical obligation for <code>@{escape(obligation.symbol)}</code></summary>"
                f"{body}</details>"
            )
    if report and report.cases:
        cases = "".join(
            f"<li><code>@{escape(case.selector)}</code> selects <code>{escape(case.label)}</code> "
            f"(<code>@{escape(case.kernel)}</code>) {_status(case.status)} · {escape(case.detail)}</li>"
            for case in report.cases
        )
        backend += f'<details><summary>Select cases</summary><ul class="sites">{cases}</ul></details>'
    diagrams = "".join(
        _circuit(f"{side} pattern", svgs[f"{link}-{side}"], pattern, kernel_links)
        for side, pattern in (("Source", rule.source), ("Target", rule.target))
    )
    site_rows = []
    for claim in sites:
        kernel = escape(f"@{claim.kernel}")
        if claim.kernel in kernel_links:
            kernel = f'<a href="#{kernel_links[claim.kernel]}">{kernel}</a>'
        source_ops = ", ".join(map(str, claim.source_ops)) or "∅"
        target_ops = ", ".join(map(str, claim.target_ops)) or "∅"
        site_rows.append(
            f"<li>{kernel} <code>{escape(claim.id)}</code> "
            f'<span class="muted">operations {source_ops} → {target_ops}</span></li>'
        )
    applications = (
        f'<ul class="sites">{"".join(site_rows)}</ul>' if site_rows else '<p class="muted">None recorded</p>'
    )
    panel = f"""
<section class="panel" id="{link}" data-panel tabindex="-1">
  <div class="panel-heading"><h2>{escape(_rule_name(rule))}</h2>{verdict}</div>
  <p class="muted">{escape(rule.kind)} rule · <code>{escape(rule.id)}</code></p>
  {backend}
  {_circuit_view(diagrams)}
  <h3>Applications</h3>
  {applications}
</section>"""
    return panel, obligation_entries


def generate_docket(
    compilation: CompilationResult | str | Path,
    output_path: str | Path = _DEFAULT_OUTPUT,
    *,
    witness_only: bool = False,
) -> None:
    """Write Docket HTML for one compilation step.

    The docket never verifies: it renders the report of the last step of a
    :class:`CheckedCompilation`, which every compiler pass returns, and which a
    refuted step's :class:`~qstack.verification.VerificationError` carries as
    its ``result``.  For any other result, or a saved step, run
    :func:`~qstack.verification.verify` first, or pass ``witness_only=True`` to
    render only the witness.
    """
    dot = shutil.which("dot")
    if dot is None:
        raise ValueError("Graphviz's dot executable is required to generate a docket")
    artifact_path = compilation.artifact_path if isinstance(compilation, CompilationResult) else Path(compilation)
    output_path = Path(output_path)
    if artifact_path is not None and (
        artifact_path.resolve() == output_path.resolve()
        or (output_path.exists() and os.path.samefile(artifact_path, output_path))
    ):
        raise ValueError("the HTML destination must differ from its inputs")
    report = None if witness_only else _own_report(compilation)
    if report is None and not witness_only:
        raise ValueError(
            "the docket renders a verification report and never verifies: pass a CheckedCompilation, "
            "or witness_only=True"
        )

    artifact = (
        compilation.read_artifact() if isinstance(compilation, CompilationResult) else load_artifact(compilation)
    )
    if isinstance(compilation, CompilationResult) and (
        compilation.witness != artifact.witness or module_text(compilation.module) != artifact.target
    ):
        raise ValueError("compilation result differs from its step artifact")
    missing_status = "NOT_CHECKED" if report else None
    panels = []
    kernel_entries, rule_entries, obligation_entries = [], [], []
    introduced_kernels = ""
    witness = artifact.witness
    if witness is not None:
        rules = {rule.id: rule for rule in witness.rules}
        rule_links = {rule.id: f"rule-{i}" for i, rule in enumerate(witness.rules)}
        kernel_links = {boundary.name: f"kernel-{i}" for i, boundary in enumerate(witness.kernels)}
        kernel_links |= {name: f"introduced-{i}" for i, name in enumerate(witness.introduced_kernels)}
        rule_results = {item.rule: item for item in report.rules} if report else {}
        kernel_results = {item.kernel: item for item in report.kernels} if report else {}
        introduced_kernels = _introduced_kernel_list(
            witness.introduced_kernels, kernel_links, kernel_results, missing_status
        )
        claims_by_kernel: dict[str, list[Claim]] = defaultdict(list)
        claims_by_rule: dict[str, list[Claim]] = defaultdict(list)
        for claim in witness.claims:
            claims_by_kernel[claim.kernel].append(claim)
            claims_by_rule[claim.rule].append(claim)

        snapshots = {}
        for projection, ir in (("source", artifact.source), ("target", artifact.target)):
            try:
                snapshots[projection] = parse_module(ir)
            except Exception:
                # A refuted witness still has recorded data edges and rule patterns.
                snapshots[projection] = None
        source_hosts = _host_tracks(snapshots["source"], claims_by_kernel, rules, "source")
        target_hosts = _host_tracks(snapshots["target"], claims_by_kernel, rules, "target")

        graphs: dict[str, _Graph] = {}
        statuses_by_kernel = {}
        for i, boundary in enumerate(witness.kernels):
            name = boundary.name
            claims = claims_by_kernel[name]
            rule_statuses = {
                rule: rule_results[rule].status if rule in rule_results else missing_status
                for rule in {claim.rule for claim in claims}
            }
            statuses_by_kernel[name] = rule_statuses
            graphs[f"kernel-{i}-graph"] = _claim_graph(
                boundary,
                claims,
                witness,
                rules,
                rule_links,
                source_hosts.get(name, {}),
                target_hosts.get(name, {}),
                rule_statuses=rule_statuses,
            )
        for i, rule in enumerate(witness.rules):
            graphs[f"rule-{i}-Source"] = _pattern_graph(rule.source, kernel_links)
            graphs[f"rule-{i}-Target"] = _pattern_graph(rule.target, kernel_links)
        introduced_patterns = {}
        if snapshots["target"] is not None:
            bodies = _kernels(snapshots["target"])
            sources = _callback_sources(snapshots["target"])
            for name in witness.introduced_kernels:
                pattern = _kernel_pattern(bodies[name], sources) if name in bodies else None
                if pattern is not None:
                    introduced_patterns[name] = pattern
                    graphs[f"{kernel_links[name]}-graph"] = _pattern_graph(pattern, kernel_links)
        svgs = _render_graphs(dot, graphs)

        for i, boundary in enumerate(witness.kernels):
            name = boundary.name
            link = f"kernel-{i}"
            claims = claims_by_kernel[name]
            check = kernel_results.get(name)
            status = check.status if check else missing_status
            detail = escape(check.detail) if check else ""
            if report and not check:
                detail = "No claim graph verdict recorded for this kernel"
            rule_statuses = statuses_by_kernel[name]
            checked_rules = sum(verdict == "VERIFIED" for verdict in rule_statuses.values())
            rule_count = f"{checked_rules}/{len(rule_statuses)} rules verified" if report else ""
            graph_summary = " · ".join(filter(None, (f"{len(claims)} claims", rule_count)))
            check_detail = f"<p>{detail}</p>" if detail else ""
            coverage = f'<span class="rule-count muted">{rule_count}</span>' if rule_count else ""
            kernel_entries.append((link, f"@{name}", coverage))
            panels.append(f"""
<section class="panel" id="{link}" data-panel tabindex="-1">
  <h2>@{escape(name)}</h2>
  {check_detail}
  <div class="graph-heading">
    <div class="panel-heading"><h3>Claim graph structure</h3>{_status(status)}</div>
    <span class="muted">{graph_summary}</span>
  </div>
  {_rule_legend(set(rule_statuses.values()))}
  <div class="graph-frame" role="region" aria-label="Claim graph for @{escape(name)}" tabindex="0">
    {svgs[f"{link}-graph"]}
  </div>
</section>""")
        for i, rule in enumerate(witness.rules):
            link = f"rule-{i}"
            verdict = rule_results.get(rule.id)
            rule_entries.append((link, _rule_name(rule), _status(verdict.status if verdict else missing_status)))
            panel, obligations = _rule_panel(
                rule, verdict, claims_by_rule[rule.id], kernel_links, svgs, link, missing_status
            )
            panels.append(panel)
            obligation_entries.extend(obligations)
        users = _kernel_users(snapshots["target"], witness.rules, kernel_links, rule_links)
        for name in witness.introduced_kernels:
            panels.append(
                _introduced_kernel_panel(
                    name,
                    introduced_patterns.get(name),
                    svgs.get(f"{kernel_links[name]}-graph"),
                    kernel_results.get(name),
                    users.get(name, []),
                    kernel_links,
                    missing_status,
                )
            )

    if not panels:
        panels.append('<p class="panel">This compilation step recorded no rules or kernels.</p>')
    template = Template(files("qstack.verification").joinpath("viewer.html").read_text(encoding="utf-8"))
    navigation = _navigation("Kernels", kernel_entries, introduced_kernels) + _navigation("Rules", rule_entries)
    if report:
        navigation += _navigation("Classical obligations", obligation_entries)
    html = template.substitute(
        filename=escape(artifact_path.name if artifact_path is not None else "In-memory step"),
        summary=(
            f"<strong>Step verdict</strong> {_status(report.status)} "
            f'<span class="muted">· {escape(report.detail)}</span>'
            if report
            else '<span class="muted">Witness only</span>'
        ),
        available_backends=_available_backends(report),
        navigation=navigation,
        panels="\n".join(panels),
    )
    output_path.write_text(html, encoding="utf-8")
