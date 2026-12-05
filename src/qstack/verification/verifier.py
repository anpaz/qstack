"""Independent verification of one qstack compilation result."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, replace
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Iterable, Literal, Sequence

from qstack.callbacks import resolve_callback
from qstack.compilation import ArtifactError, CompilationResult, load_artifact, module_text, parse_module
from qstack.verification.cache import cached_check, open_rule_cache
from qstack.verification.instruments import (
    UnsupportedInstrument,
    case_instruments,
    default_branches,
    selector_table,
    uncovered_branch,
)
from qstack.verification.model import CircuitRule, Correction, InstrumentRule, Selection
from qstack.verification.plugins import (
    BackendAttempt,
    CallbackObligation,
    CaseResult,
    RuleBackend,
    RuleResult,
    Status,
    installed_rule_backends,
    supports_encoding,
    supports_rule,
)
from qstack.verification.rules import check_structural_rule, rule_id
from qstack.verification.witness_check import KernelResult, WitnessError, check_witness_structure

logger = logging.getLogger("qstack.verification")
StepStatus = Status | Literal["VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"]


def _with_correction_case_status(result: RuleResult) -> RuleResult:
    if result.status != "REFUTED" and any(case.status == "REFUTED" for case in result.cases):
        return replace(result, status="REFUTED", detail="one or more correction cases were refuted")
    if result.status == "VERIFIED" and any(case.status == "UNSUPPORTED" for case in result.cases):
        detail = f"{result.detail.rstrip('.')}. One or more correction cases are unsupported."
        return replace(result, status="UNSUPPORTED", detail=detail)
    return result


def _check_with_backends(
    rule: CircuitRule | InstrumentRule,
    kind: str,
    configured: Sequence[RuleBackend],
    encoding_kind: str,
    db,
    identifier: str,
) -> tuple[RuleResult, list[BackendAttempt]]:
    """Return the first decisive verdict among the configured backends, and every attempt."""
    outcome = RuleResult(
        rule.id,
        "none",
        "UNSUPPORTED",
        f"no configured rule backend supports {encoding_kind} encodings for {kind} rules",
    )
    candidates = (
        cached_check(
            db, identifier, getattr(backend, "name", ""), getattr(backend, "version", None),
            partial(backend.check, rule),
        )
        for backend in configured if supports_encoding(backend, encoding_kind) and supports_rule(backend, rule)
    )
    return _first_verdict(candidates, outcome)


def _first_verdict(
    candidates: Iterable[RuleResult], outcome: RuleResult
) -> tuple[RuleResult, list[BackendAttempt]]:
    attempts: list[BackendAttempt] = []
    for checked in candidates:
        candidate = _with_correction_case_status(checked)
        attempts.append(BackendAttempt.from_result(candidate))
        if candidate.status != "UNSUPPORTED":
            return candidate, attempts
        # Keep case evidence when a later backend can only decline.
        if candidate.cases or not outcome.cases:
            outcome = candidate
    return outcome, attempts


def _outcomes_text(outcomes: tuple[tuple[int, int], ...]) -> str:
    return " and ".join(f"bit {bit} is {value}" for bit, value in outcomes)


def _case_claim(case: Correction, selection: Selection) -> tuple[str, str]:
    """What a case claims under its tag, and how its failure reads."""
    if case.is_default:
        if default_branches(selection) is None:
            return "keeps the logical action on every noiseless branch", "does not keep the logical action"
        return (
            "keeps the logical action on every branch no other case claims",
            "does not keep the logical action on a branch no other case claims",
        )
    when = f" when {_outcomes_text(case.outcomes)}" if case.outcomes else ""
    if case.fixes is None:
        return f"keeps the logical action{when}", f"does not keep the logical action{when}"
    qubit, pauli = case.fixes
    return f"fixes {pauli} on qubit {qubit}{when}", f"does not fix {pauli} on qubit {qubit}{when}"


def _check_case(
    label: str,
    case: Correction,
    selection: Selection,
    instruments: tuple[InstrumentRule, ...],
    check,
) -> tuple[CaseResult, list[RuleResult], list[BackendAttempt]]:
    """Check one case on every instrument its tag gives it; it holds if each does."""
    claim, failure = _case_claim(case, selection)
    outcomes: list[RuleResult] = []
    attempts: list[BackendAttempt] = []
    for instrument in instruments:
        outcome, tried = check(instrument)
        outcomes.append(outcome)
        attempts.extend(tried)
    refuted = next((outcome for outcome in outcomes if outcome.status == "REFUTED"), None)
    unsupported = next((outcome for outcome in outcomes if outcome.status == "UNSUPPORTED"), None)
    if refuted is not None:
        status, detail = "REFUTED", f"{failure}: {refuted.detail}"
    elif unsupported is not None:
        status, detail = "UNSUPPORTED", unsupported.detail
    elif not instruments:
        status, detail = "VERIFIED", "claims no branch: the other cases cover every value of the select's bits"
    else:
        status, detail = "VERIFIED", claim
    return CaseResult(selection.symbol, label, case.kernel, status, detail), outcomes, attempts


def _check_fixup(rule: InstrumentRule, check) -> tuple[RuleResult, list[BackendAttempt]]:
    """Check each case of a fixup's select on its own, under what its tag assumes.

    The selector is opaque, so the rule holds only if every case keeps the
    logical action under its tag, and the cases, by their tags alone, cover
    every branch the select can take without noise.  What the selector must
    return is read off the tags and reported as a classical obligation when
    the tags determine it.
    """
    try:
        selection, instruments = case_instruments(rule)
        uncovered = uncovered_branch(selection)
        table = selector_table(selection)
    except UnsupportedInstrument as exc:
        result = RuleResult(rule.id, "structural", "UNSUPPORTED", str(exc))
        return result, [BackendAttempt.from_result(result)]
    cases: list[CaseResult] = []
    outcomes: list[RuleResult] = []
    attempts: list[BackendAttempt] = []
    for label, case_rules in instruments:
        case, checked, tried = _check_case(
            label, selection.cases[label], selection, case_rules, check
        )
        cases.append(case)
        outcomes.extend(checked)
        attempts.extend(tried)
    refuted = [case.label for case in cases if case.status == "REFUTED"]
    details = {outcome.detail for outcome in outcomes}
    status: Status
    if uncovered is not None:
        bits = "".join(map(str, uncovered))
        status, detail = "REFUTED", f"no case claims the branch where the select's bits are {bits}"
    elif refuted:
        status, detail = "REFUTED", f"correction cases {', '.join(refuted)} were refuted"
    elif any(case.status == "UNSUPPORTED" for case in cases):
        status = "UNSUPPORTED"
        detail = details.pop() if len(details) == 1 else "one or more correction cases could not be checked"
    else:
        status, detail = (
            "VERIFIED",
            "every case keeps the logical action under its tag, and the cases cover every branch",
        )
    backends = tuple(dict.fromkeys(outcome.backend for outcome in outcomes)) or ("structural",)
    versions = {outcome.backend_version for outcome in outcomes}
    covered = tuple(
        dict.fromkeys(
            kernel for outcome in outcomes if outcome.status == "VERIFIED" for kernel in outcome.covered_kernels
        )
    )
    obligations = ()
    if table:
        identity = resolve_callback(selection.symbol)
        obligations = (
            CallbackObligation("selector", selection.symbol, identity.source, identity.implementation, table),
        )
    result = RuleResult(
        rule.id,
        ", ".join(backends),
        status,
        detail,
        backend_version=versions.pop() if len(backends) == 1 and len(versions) == 1 else None,
        obligations=obligations,
        cases=tuple(cases),
        covered_kernels=covered,
    )
    return result, list(dict.fromkeys(attempts))


@dataclass(frozen=True)
class VerificationReport:
    status: StepStatus
    detail: str
    artifact_path: str | None
    rules: tuple[RuleResult, ...] = ()
    kernels: tuple[KernelResult, ...] = ()
    artifact_sha256: str | None = None
    available_backends: tuple[str, ...] | None = None

    @property
    def backends_used(self) -> tuple[tuple[str, str | None], ...]:
        """Return the recorded rule backends and their known versions."""
        backends: dict[tuple[str, str | None], None] = {}
        for rule in self.rules:
            if rule.attempts is not None:
                backends.update(dict.fromkeys((attempt.backend, attempt.backend_version) for attempt in rule.attempts))
            elif rule.backend != "none":
                backends[rule.backend, rule.backend_version] = None
        versioned = {name for name, version in backends if version is not None}
        return tuple((name, version) for name, version in backends if version is not None or name not in versioned)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> VerificationReport:
        """Read a verification report written by :meth:`save`."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            rules = [_with_correction_case_status(RuleResult.from_dict(rule)) for rule in data.pop("rules", [])]
            kernels = tuple(KernelResult(**kernel) for kernel in data.pop("kernels", []))
            if data.get("available_backends") is not None:
                data["available_backends"] = tuple(data["available_backends"])
            return cls(**data, rules=tuple(rules), kernels=kernels)
        except (TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"malformed verification report {path}") from exc


@dataclass(frozen=True)
class _FixupVerdict:
    verdict: RuleResult
    branches: tuple[RuleResult, ...]

    @classmethod
    def from_dict(cls, data):
        return cls(RuleResult.from_dict(data["verdict"]), tuple(RuleResult.from_dict(r) for r in data["branches"]))


def _fixup_for_backend(rule: InstrumentRule, backend: RuleBackend) -> _FixupVerdict:
    branches = []

    def check(instrument):
        result = _with_correction_case_status(backend.check(instrument))
        branches.append(result)
        return result, [BackendAttempt.from_result(result)]

    verdict, attempts = _check_fixup(rule, check)
    return _FixupVerdict(replace(verdict, attempts=tuple(attempts)), tuple(branches))


def _verify_fixup(rule: InstrumentRule, configured, encoding_kind, db, identifier: str):
    verdicts = []
    unresolved = set()
    for backend in configured:
        if not supports_encoding(backend, encoding_kind) or not supports_rule(backend, rule):
            continue
        checked = cached_check(
            db, identifier, backend.name, getattr(backend, "version", None),
            partial(_fixup_for_backend, rule, backend), decode=_FixupVerdict.from_dict,
        )
        declined = {i for i, branch in enumerate(checked.branches) if branch.status == "UNSUPPORTED"}
        unresolved = unresolved & declined if verdicts else declined
        verdicts.append(checked)
        if not unresolved:
            break
    if len(verdicts) == 1:
        result = verdicts[0].verdict
        return result, list(result.attempts or ())

    # Use the first decisive backend for each branch, including when the
    # evidence comes from different whole-rule verdicts.
    rows = zip(*(item.branches for item in verdicts), strict=True)

    def check(instrument):
        default = RuleResult(
            instrument.id, "none", "UNSUPPORTED",
            f"no configured rule backend supports {encoding_kind} encodings for fixup rules",
        )
        return _first_verdict(next(rows) if verdicts else (), default)

    return _check_fixup(rule, check)


def verify(
    result: CompilationResult | str | Path,
    *,
    backends: Sequence[RuleBackend] | None = None,
    cache: bool = True,
) -> VerificationReport:
    """Check a compilation result or saved step against its witness.

    Kernel verdicts describe claim-graph structure and expansion. Rule verdicts
    describe the local semantics checks, and the overall verdict applies to
    the whole step. The report records installed backends and any explicit
    backends supplied for this run. For IR validation, use
    :func:`qstack.validation.validate_module`.
    """
    installed = installed_rule_backends()
    configured = installed if backends is None else tuple(backends)
    backend_names = ["structural", *(backend.name for backend in installed)]
    if backends is not None:
        backend_names.extend(name for backend in configured if (name := getattr(backend, "name", None)))
    available_backends = tuple(dict.fromkeys(backend_names))

    saved_path = result.artifact_path if isinstance(result, CompilationResult) else result
    if saved_path is None:
        return VerificationReport(
            "UNSUPPORTED",
            "result has no compilation step artifact",
            None,
            available_backends=available_backends,
        )
    artifact_path = str(saved_path)
    artifact_sha256 = None
    try:
        artifact = load_artifact(saved_path)
        artifact_sha256 = artifact.fingerprint()
        if isinstance(result, CompilationResult):
            if module_text(result.module) != artifact.target:
                raise ArtifactError("result module differs from recorded target IR")
            if result.witness != artifact.witness:
                raise ArtifactError("result witness differs from recorded witness")
        source = parse_module(artifact.source)
        target = parse_module(artifact.target)
    except Exception as exc:
        logger.debug("artifact %s rejected: %s", artifact_path, exc)
        return VerificationReport(
            "REFUTED",
            str(exc),
            artifact_path,
            artifact_sha256=artifact_sha256,
            available_backends=available_backends,
        )
    if artifact.witness is None:
        return VerificationReport(
            "UNSUPPORTED",
            "compiler emitted no witness",
            artifact_path,
            artifact_sha256=artifact_sha256,
            available_backends=available_backends,
        )
    kernels: list[KernelResult] = []
    try:
        check_witness_structure(source, target, artifact.witness, record_kernel=kernels.append)
    except WitnessError as exc:
        logger.debug("artifact %s witness structure refuted: %s", artifact_path, exc)
        return VerificationReport(
            "REFUTED",
            str(exc),
            artifact_path,
            kernels=tuple(kernels),
            artifact_sha256=artifact_sha256,
            available_backends=available_backends,
        )
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        logger.debug("artifact %s has a malformed witness: %s", artifact_path, exc)
        return VerificationReport(
            "REFUTED",
            f"malformed witness: {exc}",
            artifact_path,
            kernels=tuple(kernels),
            artifact_sha256=artifact_sha256,
            available_backends=available_backends,
        )

    encoding = artifact.witness.encoding
    encoding_kind = "identity" if encoding.is_identity else "stabilizer"
    results: list[RuleResult] = []
    try:
        structural_version = version("qstack")
    except PackageNotFoundError:
        structural_version = None
    with open_rule_cache(cache) as db:
        for rule in artifact.witness.rules:
            sites = tuple(claim.id for claim in artifact.witness.claims if claim.rule == rule.id)
            structural_check = partial(check_structural_rule, rule, source, target, encoding)
            if rule.kind == "identity":
                checked_rule = cached_check(
                    db, rule_id(rule, source, target, encoding), "structural", structural_version, structural_check
                )
            else:
                checked_rule = structural_check()
            if isinstance(checked_rule, RuleResult):
                outcome, attempts = checked_rule, [BackendAttempt.from_result(checked_rule)]
            else:
                identifier = rule_id(rule, source, target, encoding, projected=checked_rule)
                if isinstance(checked_rule, InstrumentRule) and checked_rule.kind == "fixup":
                    outcome, attempts = _verify_fixup(checked_rule, configured, encoding_kind, db, identifier)
                else:
                    outcome, attempts = _check_with_backends(
                        checked_rule, rule.kind, configured, encoding_kind, db, identifier
                    )
            logger.debug("rule %s at %s: %s %s", rule.id, sites, outcome.status, outcome.detail)
            results.append(replace(outcome, rule=rule.id, sites=sites, attempts=tuple(attempts)))
    checked_helpers = {}
    callback_rows: dict[tuple[str, str], int | str] = {}
    conflicting_rows = False
    for item in results:
        if item.status != "VERIFIED" and not (
            item.status == "UNSUPPORTED" and any(case.status == "VERIFIED" for case in item.cases)
        ):
            continue
        checked_helpers.update(dict.fromkeys(item.covered_kernels, item.backend))
        checked_helpers.update({case.kernel: item.backend for case in item.cases if case.status == "VERIFIED"})
        for obligation in item.obligations:
            for bits, required in obligation.outcomes.items():
                key = obligation.symbol, bits
                if callback_rows.setdefault(key, required) != required:
                    conflicting_rows = True
    kernels = [
        (
            KernelResult(kernel.kernel, "VERIFIED", f"checked by {checked_helpers[kernel.kernel]} in a fixup rule")
            if kernel.kernel in artifact.witness.introduced_kernels and kernel.kernel in checked_helpers
            else kernel
        )
        for kernel in kernels
    ]
    cases = tuple(case for item in results for case in item.cases)
    if any(item.status == "REFUTED" for item in results):
        status: StepStatus = "REFUTED"
        detail = "one or more rules were refuted"
    elif any(case.status == "UNSUPPORTED" for case in cases):
        status = "UNSUPPORTED"
        detail = "one or more correction cases could not be checked"
    elif any(item.status == "UNSUPPORTED" for item in results):
        status = "UNSUPPORTED"
        detail = "one or more rules could not be checked"
    elif any(kernel.status == "UNSUPPORTED" for kernel in kernels):
        status = "UNSUPPORTED"
        detail = "introduced kernels could not be verified"
    elif conflicting_rows:
        status = "UNSUPPORTED"
        detail = "independently derived callback tables disagree on a common input"
    elif any(item.obligations for item in results):
        status = "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
        detail = "quantum rules verified with pending callback obligations"
    else:
        status = "VERIFIED"
        detail = "claim graphs and rules verified"
    return VerificationReport(
        status,
        detail,
        artifact_path,
        tuple(results),
        tuple(kernels),
        artifact_sha256,
        available_backends=available_backends,
    )
