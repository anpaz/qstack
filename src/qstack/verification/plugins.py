"""Discover and invoke independently packaged circuit-rule verifiers."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from functools import cached_property
from importlib.metadata import EntryPoint, entry_points
from typing import Literal, Mapping, Protocol

from qstack.callbacks import resolve_callback
from qstack.verification.model import CircuitRule, InstrumentRule

Status = Literal["VERIFIED", "REFUTED", "UNSUPPORTED"]
EncodingKind = Literal["identity", "stabilizer"]
_IDENTITY_ONLY = ("identity",)
_GATE_ONLY = ("gate",)


@dataclass(frozen=True)
class CallbackObligation:
    """What a new callback must do, for a classical verifier to check.

    A selector's is a table, ``outcomes``, from a value of its bits to the
    case it must return.  A decoder's is its measurement rule's premise about
    logical Z: on every word of bits whose parity under each of
    ``stabilizers`` is even, or odd if its sign is ``-``, it returns the
    parity of the bits under ``logical_z``, flipped by a ``-`` sign.
    """

    kind: Literal["decoder", "selector"]
    symbol: str
    source: str
    implementation: str
    outcomes: dict[str, int | str] = field(default_factory=dict)
    preserves_context: bool = True
    logical_z: str | None = None
    stabilizers: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaseResult:
    selector: str
    label: str
    kernel: str
    status: Status
    detail: str


@dataclass(frozen=True)
class BackendAttempt:
    """The outcome of invoking one verifier on a rule."""

    backend: str
    status: Status
    detail: str
    backend_version: str | None = None

    @classmethod
    def from_result(cls, result: RuleResult) -> BackendAttempt:
        return cls(result.backend, result.status, result.detail, result.backend_version)


@dataclass(frozen=True)
class RuleResult:
    rule: str
    backend: str
    status: Status
    detail: str
    raw_result: str | None = None
    backend_version: str | None = None
    configuration: dict[str, object] = field(default_factory=dict)
    sites: tuple[str, ...] = ()
    attempts: tuple[BackendAttempt, ...] | None = None
    obligations: tuple[CallbackObligation, ...] = ()
    cases: tuple[CaseResult, ...] = ()
    covered_kernels: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict) -> "RuleResult":
        data = dict(data)
        data["sites"] = tuple(data.get("sites", ()))
        if (attempts := data.get("attempts")) is not None:
            data["attempts"] = tuple(BackendAttempt(**item) for item in attempts)
        data["cases"] = tuple(CaseResult(**item) for item in data.get("cases", ()))
        data["obligations"] = tuple(
            CallbackObligation(**{**item, "stabilizers": tuple(item.get("stabilizers", ()))})
            for item in data.get("obligations", ())
        )
        data["covered_kernels"] = tuple(data.get("covered_kernels", ()))
        return cls(**data)


class RuleBackend(Protocol):
    """A circuit checker with an optional `supported_encodings` tuple."""

    name: str

    def check(self, rule: CircuitRule | InstrumentRule) -> RuleResult: ...


def supports_encoding(backend: RuleBackend, encoding: EncodingKind) -> bool:
    supported = getattr(backend, "supported_encodings", _IDENTITY_ONLY)
    return isinstance(supported, tuple) and encoding in supported


def supports_rule(backend: RuleBackend, rule: CircuitRule | InstrumentRule) -> bool:
    kinds = getattr(backend, "supported_rule_kinds", _GATE_ONLY)
    kind = rule.kind if isinstance(rule, InstrumentRule) else "gate"
    return isinstance(kinds, tuple) and kind in kinds


@dataclass(frozen=True)
class ExternalRuleBackend:
    """Adapter for an installed verifier of serialized circuit rules."""

    entry_point: EntryPoint

    @property
    def name(self) -> str:
        return self.entry_point.name

    @cached_property
    def version(self) -> str | None:
        dist = getattr(self.entry_point, "dist", None)
        return dist.version if dist is not None else None

    @cached_property
    def _checker(self):
        return self.entry_point.load()

    @cached_property
    def supported_encodings(self) -> tuple[EncodingKind, ...]:
        try:
            supported = getattr(self._checker, "supported_encodings", _IDENTITY_ONLY)
        except Exception:
            # Let ordinary requests surface the load error through check().
            return _IDENTITY_ONLY
        return supported if isinstance(supported, tuple) else ()

    @cached_property
    def supported_rule_kinds(self) -> tuple[str, ...]:
        try:
            kinds = getattr(self._checker, "supported_rule_kinds", _GATE_ONLY)
        except Exception:
            return _GATE_ONLY
        return kinds if isinstance(kinds, tuple) else ()

    def check(self, rule: CircuitRule | InstrumentRule) -> RuleResult:
        try:
            encoding_kind = "identity" if rule.encoding.is_identity else "stabilizer"
            if not supports_encoding(self, encoding_kind):
                return RuleResult(
                    rule.id, self.name, "UNSUPPORTED", f"backend does not support {encoding_kind} encodings"
                )
            if not supports_rule(self, rule):
                return RuleResult(rule.id, self.name, "UNSUPPORTED", "backend does not support this rule kind")
            data = asdict(rule)
            if rule.encoding.is_identity:
                # Preserve the existing plugin payload for ordinary rules.
                del data["encoding"]
            payload = json.loads(json.dumps(data, allow_nan=False))
            verdict = self._checker(payload)
            if not isinstance(verdict, Mapping):
                raise ValueError("verifier did not return a verdict mapping")
            if verdict.get("rule") != rule.id:
                raise ValueError("verifier returned a verdict for a different rule")
            status = verdict.get("status")
            if status not in ("VERIFIED", "REFUTED", "UNSUPPORTED"):
                raise ValueError(f"invalid verifier status {status!r}")
            detail = verdict.get("detail")
            if not isinstance(detail, str):
                raise ValueError("verifier verdict has no detail string")
            configuration = verdict.get("configuration", {})
            if not isinstance(configuration, dict):
                raise ValueError("verifier configuration is not a dictionary")
            raw_result = verdict.get("raw_result")
            backend_version = verdict.get("backend_version")
            if raw_result is not None and not isinstance(raw_result, str):
                raise ValueError("verifier raw result is not a string")
            if backend_version is not None and not isinstance(backend_version, str):
                raise ValueError("verifier version is not a string")
            obligations = []
            for obligation in verdict.get("obligations", ()):
                symbol = obligation["symbol"]
                identity = resolve_callback(symbol)
                outcomes = obligation.get("outcomes", {})
                kind = obligation["kind"]
                if kind not in ("decoder", "selector") or not isinstance(outcomes, dict):
                    raise ValueError("invalid callback obligation")
                obligations.append(
                    CallbackObligation(
                        kind,
                        symbol,
                        identity.source,
                        identity.implementation,
                        outcomes,
                        logical_z=obligation.get("logical_z"),
                        stabilizers=tuple(obligation.get("stabilizers", ())),
                    )
                )
            cases = tuple(CaseResult(**case) for case in verdict.get("cases", ()))
            if any(case.status not in ("VERIFIED", "REFUTED", "UNSUPPORTED") for case in cases):
                raise ValueError("invalid case verdict")
            covered = tuple(verdict.get("covered_kernels", ()))
            if any(not isinstance(name, str) for name in covered):
                raise ValueError("invalid checked kernel name")
            json.dumps(verdict, allow_nan=False)
            return RuleResult(
                rule.id,
                self.name,
                status,
                detail,
                raw_result,
                backend_version,
                configuration,
                obligations=tuple(obligations),
                cases=cases,
                covered_kernels=covered,
            )
        except Exception as exc:
            return RuleResult(rule.id, self.name, "UNSUPPORTED", f"external verifier failed: {exc}")


def installed_rule_backends() -> tuple[ExternalRuleBackend, ...]:
    """Discover all installed rule checkers without loading the entry points."""
    return tuple(
        ExternalRuleBackend(point)
        for point in sorted(entry_points(group="qstack.rule_verifiers"), key=lambda point: point.name)
    )
