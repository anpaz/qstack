"""Independent verification of qstack compilation results, one step at a time."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Iterable, Literal, Sequence

from qstack.callbacks import resolve_callback
from qstack.compilation import ArtifactError, CompilationResult, load_artifact, module_text, parse_module
from qstack.validation import validate_module
from qstack.verification.cache import cached_check, open_rule_cache
from qstack.verification.instruments import selections, selector_table
from qstack.verification.model import CircuitRule, InstrumentRule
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


def _with_case_status(result: RuleResult) -> RuleResult:
    if result.status != "REFUTED" and any(case.status == "REFUTED" for case in result.cases):
        return replace(result, status="REFUTED", detail="one or more select cases were refuted")
    if result.status == "VERIFIED" and any(case.status == "UNSUPPORTED" for case in result.cases):
        detail = f"{result.detail.rstrip('.')}. One or more select cases are unsupported."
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
            db,
            identifier,
            getattr(backend, "name", ""),
            getattr(backend, "version", None),
            partial(backend.check, rule),
        )
        for backend in configured
        if supports_encoding(backend, encoding_kind) and supports_rule(backend, rule)
    )
    return _first_verdict(candidates, outcome)


def _first_verdict(candidates: Iterable[RuleResult], outcome: RuleResult) -> tuple[RuleResult, list[BackendAttempt]]:
    attempts: list[BackendAttempt] = []
    for checked in candidates:
        candidate = _with_case_status(checked)
        attempts.append(BackendAttempt.from_result(candidate))
        if candidate.status != "UNSUPPORTED":
            return candidate, attempts
        # Keep case evidence when a later backend can only decline.
        if candidate.cases or not outcome.cases:
            outcome = candidate
    return outcome, attempts


def _claims_text(claims: tuple[tuple[tuple[int, int], ...], ...]) -> str:
    return " or ".join(" and ".join(f"bit {bit} is {value}" for bit, value in claim) or "always" for claim in claims)


def _obligations(rule: InstrumentRule) -> tuple[CallbackObligation, ...]:
    """The classical obligations the witness states for a rule's new callbacks.

    A selector's is read off the tags of its select's cases, and a decoder's
    is the premise its measurement rule states.  Neither comes from a backend,
    and qstack checks neither: they are handed to a classical verifier.
    """
    obligations = []
    for selection in selections(rule):
        table = selector_table(selection)
        if table:
            identity = resolve_callback(selection.symbol)
            obligations.append(
                CallbackObligation("selector", selection.symbol, identity.source, identity.implementation, table)
            )
    decoder = rule.decoder
    if decoder is not None and decoder.premise is not None:
        identity = resolve_callback(decoder.symbol)
        obligations.append(
            CallbackObligation(
                "decoder",
                decoder.symbol,
                identity.source,
                identity.implementation,
                logical_z=decoder.premise.logical_z,
                stabilizers=decoder.premise.stabilizers,
            )
        )
    return tuple(obligations)


def _with_witness_claims(result: RuleResult, rule: CircuitRule | InstrumentRule) -> RuleResult:
    """Add what the witness states about a rule to a backend's verdict on it.

    The obligations come from the witness.  A verified rule covers the helper
    and case kernels it uses, and verifies every case of its selects, since a
    backend checked each case on the values its tags claim.
    """
    if not isinstance(rule, InstrumentRule):
        return result
    obligations = (*_obligations(rule), *result.obligations)
    if result.status != "VERIFIED":
        return replace(result, obligations=obligations)
    cases = result.cases or tuple(
        CaseResult(
            selection.symbol,
            case.label,
            case.kernel,
            "VERIFIED",
            f"keeps the logical action when {_claims_text(case.claims)}" if case.claims else "is never selected",
        )
        for selection in selections(rule)
        for case in selection.cases
    )
    covered = tuple(dict.fromkeys((*result.covered_kernels, *rule.helpers)))
    return replace(result, obligations=obligations, cases=cases, covered_kernels=covered)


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
            rules = [_with_case_status(RuleResult.from_dict(rule)) for rule in data.pop("rules", [])]
            kernels = tuple(KernelResult(**kernel) for kernel in data.pop("kernels", []))
            if data.get("available_backends") is not None:
                data["available_backends"] = tuple(data["available_backends"])
            return cls(**data, rules=tuple(rules), kernels=kernels)
        except (TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"malformed verification report {path}") from exc


class VerificationError(Exception):
    """A step of a compilation was refuted; ``report`` says why."""

    def __init__(self, report: VerificationReport):
        super().__init__(f"compilation step refuted: {report.detail}")
        self.report = report


_STRENGTH = {"UNSUPPORTED": 0, "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS": 1, "VERIFIED": 2}


@dataclass(frozen=True)
class CheckedCompilation(CompilationResult):
    """A compilation result whose every step was checked, none refuted.

    It compiles and runs like any result.  ``reports`` holds one report per
    step, oldest first; ``status`` is the weakest along the chain, since the
    program is only as verified as its least verified step.  A program that
    entered the pipeline and was never compiled has no reports and is
    ``VERIFIED``: it is its own source.
    """

    reports: tuple[VerificationReport, ...] = field(default=(), repr=False)

    @property
    def report(self) -> VerificationReport | None:
        """The report of the last step."""
        return self.reports[-1] if self.reports else None

    @property
    def status(self) -> StepStatus:
        return min((report.status for report in self.reports), key=_STRENGTH.__getitem__, default="VERIFIED")

    @property
    def obligations(self) -> tuple[CallbackObligation, ...]:
        """What the callbacks the steps introduced must compute, from every step."""
        found: list[CallbackObligation] = []
        for report in self.reports:
            for rule in report.rules:
                found.extend(obligation for obligation in rule.obligations if obligation not in found)
        return tuple(found)


def verify(
    result: CompilationResult,
    *,
    backends: Sequence[RuleBackend] | None = None,
    cache: bool = True,
) -> CheckedCompilation:
    """Check every step of a compilation not checked yet, oldest first.

    Returns the result as a :class:`CheckedCompilation`, to compile further or
    run.  A step that cannot be checked leaves the result ``UNSUPPORTED``;
    a refuted step raises :class:`VerificationError` with its report.
    Compiling from a checked result and verifying again checks only the new
    steps.  For IR validation, use :func:`qstack.validation.validate_module`.
    """
    if not isinstance(result, CompilationResult):
        raise TypeError("verify takes a compilation result; load a saved step with CompilationResult.load")
    if isinstance(result, CheckedCompilation):
        return result
    pending: list[CompilationResult] = []
    current: CompilationResult | None = result
    while current is not None and not isinstance(current, CheckedCompilation):
        if current.artifact is not None or current.artifact_path is not None:
            pending.append(current)
        current = current.source
    reports = list(current.reports) if isinstance(current, CheckedCompilation) else []
    for step in reversed(pending):
        report = _check_step(step, backends=backends, cache=cache)
        if report.status == "REFUTED":
            raise VerificationError(report)
        reports.append(report)
    return CheckedCompilation(
        result.module, result.witness, result.artifact_path, result.source, tuple(reports), artifact=result.artifact
    )


def _check_step(
    result: CompilationResult | str | Path,
    *,
    backends: Sequence[RuleBackend] | None = None,
    cache: bool = True,
) -> VerificationReport:
    """Check one compilation step, or a saved one, against its witness, and never raise.

    Kernel verdicts describe claim-graph structure and expansion. Rule verdicts
    describe the local semantics checks, and the overall verdict applies to
    the whole step. The report records installed backends and any explicit
    backends supplied for this run.  :func:`verify` and the docket use it.
    """
    installed = installed_rule_backends()
    configured = installed if backends is None else tuple(backends)
    backend_names = ["structural", *(backend.name for backend in installed)]
    if backends is not None:
        backend_names.extend(name for backend in configured if (name := getattr(backend, "name", None)))
    available_backends = tuple(dict.fromkeys(backend_names))

    saved_path = result.artifact_path if isinstance(result, CompilationResult) else result
    if isinstance(result, CompilationResult) and saved_path is None and result.artifact is None:
        return VerificationReport(
            "UNSUPPORTED",
            "result has no compilation step artifact",
            None,
            available_backends=available_backends,
        )
    artifact_path = str(saved_path) if saved_path is not None else None
    artifact_sha256 = None
    try:
        artifact = result.read_artifact() if isinstance(result, CompilationResult) else load_artifact(result)
        artifact_sha256 = artifact.fingerprint()
        if isinstance(result, CompilationResult):
            if module_text(result.module) != artifact.target:
                raise ArtifactError("result module differs from recorded target IR")
            if result.witness != artifact.witness:
                raise ArtifactError("result witness differs from recorded witness")
        if isinstance(result, CompilationResult) and saved_path is None and result.source is not None:
            target = result.module
            validate_module(target)
            source = result.source.module
            if module_text(source) == artifact.source:
                validate_module(source)
            else:
                # A later edit to the source does not change the recorded step.
                source = parse_module(artifact.source)
        else:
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
                outcome, attempts = _check_with_backends(
                    checked_rule, rule.kind, configured, encoding_kind, db, identifier
                )
                outcome = _with_witness_claims(outcome, checked_rule)
            logger.debug("rule %s at %s: %s %s", rule.id, sites, outcome.status, outcome.detail)
            results.append(replace(outcome, rule=rule.id, sites=sites, attempts=tuple(attempts)))
    checked_helpers = {}
    callback_rows: dict[tuple[str, str], object] = {}
    conflicting_rows = False
    for item in results:
        if item.status != "VERIFIED":
            continue
        checked_helpers.update(dict.fromkeys(item.covered_kernels, item.backend))
        checked_helpers.update({case.kernel: item.backend for case in item.cases if case.status == "VERIFIED"})
        for obligation in item.obligations:
            rows: dict[str, object] = dict(obligation.outcomes)
            if obligation.logical_z is not None:
                rows["premise"] = (obligation.logical_z, obligation.stabilizers)
            for key, required in rows.items():
                if callback_rows.setdefault((obligation.symbol, key), required) != required:
                    conflicting_rows = True
    kernels = [
        (
            KernelResult(
                kernel.kernel, "VERIFIED", f"checked by {checked_helpers[kernel.kernel]} in the rule that uses it"
            )
            if kernel.kernel in artifact.witness.introduced_kernels and kernel.kernel in checked_helpers
            else kernel
        )
        for kernel in kernels
    ]
    if any(item.status == "REFUTED" for item in results):
        status: StepStatus = "REFUTED"
        detail = "one or more rules were refuted"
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
