"""Quivalence's verdicts on the steps of qstack's passes."""

import logging
import sqlite3
from contextlib import closing
from importlib.metadata import version
from types import SimpleNamespace

import pytest

from qstack.compilation import CompilationResult, module_text
from qstack.dialect.cliffords import ZOp
from qstack.passes import (
    SteaneLowering,
    lower_cliffords_to_atoms,
    lower_encodings,
    lower_factories,
    lower_surface_code,
    lower_t_injection,
)
from qstack.passes import encodings, t_injection
from qstack.passes.cliffords2h2 import CliffordsToH2Lowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import VerificationError, installed_rule_backends
from qstack.verification.instruments import project_instrument
from qstack.verification.model import CaseTag
from qstack.verification.plugins import ExternalRuleBackend
from qstack.verification.rules import check_structural_rule, rule_id
from qstack.verification.verifier import _check_step
from tests.support import FOUR_T, ONE, fixup, require_backends, steane_step, verdict_of


def test_quivalence_accepts_the_global_phase_of_the_h2_lowering():
    # X lowers to U1(pi, 0), which is X up to a global phase.
    step = CliffordsToH2Lowering().run(compile_qasm(ONE))
    quivalence = next(backend for backend in installed_rule_backends() if backend.name == "quivalence")
    report = _check_step(step, backends=(quivalence,), cache=False)
    assert report.status == "VERIFIED"
    verdict = verdict_of(report, step, "gate")
    assert (verdict.status, verdict.backend) == ("VERIFIED", "quivalence")


def test_a_chain_through_t_injection_carries_the_selector_obligation():
    registry = CallbackRegistry()
    atoms = lower_cliffords_to_atoms(lower_t_injection(compile_qasm(FOUR_T), registry))

    assert [report.status for report in atoms.reports] == ["VERIFIED_MODULO_CLASSICAL_OBLIGATIONS", "VERIFIED"]
    assert atoms.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert [obligation.kind for obligation in atoms.obligations] == ["selector"]


def test_the_factory_encoder_and_atoms_steps_verify_and_run():
    registry = CallbackRegistry()
    factory_step = lower_factories(steane_step(registry))
    encoder_step = lower_encodings(factory_step)
    atoms = lower_cliffords_to_atoms(encoder_step)
    for result, kind, backend in (
        (factory_step, "unfold", ("structural",)),
        # The first installed backend that decides the rule checks it.
        (encoder_step, "encoder", ("pauliverse", "qcec", "quivalence")),
        (atoms, "preparation", ("quivalence",)),
    ):
        report = _check_step(result)
        assert report.status == "VERIFIED"
        verdict = verdict_of(report, result, kind)
        assert (verdict.status, len(verdict.sites)) == ("VERIFIED", 4)
        assert verdict.backend in backend
    # The atoms step builds each one-qubit magic state from sx and rz.
    assert not any(op.name == "magic.t_state" for op in atoms.module.walk())
    # Each magic state is built encoded, so the program still always measures 1.
    assert {tuple(Machine(num_qubits=14, registry=registry).single_shot(encoder_step)) for _ in range(3)} == {(1,)}


@pytest.mark.parametrize("change", ["drop-a-gate", "wrong-seed"])
def test_a_wrong_encoder_is_refuted(change, monkeypatch):
    gates = encodings.encoder(SteaneLowering.encoding)
    wrong = gates[:-1] if change == "drop-a-gate" else (("S", (0,)), *gates)
    monkeypatch.setattr(encodings, "encoder", lambda encoding: wrong)
    source = lower_factories(steane_step(CallbackRegistry()))
    with pytest.raises(VerificationError) as refused:
        lower_encodings(source)
    step = refused.value.result
    report = _check_step(step, cache=False)
    assert report.status == "REFUTED"
    verdict = verdict_of(report, step, "encoder")
    assert verdict.status == "REFUTED" and verdict.backend in ("pauliverse", "qcec", "quivalence")
    assert "does not encode every state" in verdict.detail


def test_encoder_width_is_decided_by_each_plugin(tmp_path):
    quivalence = pytest.importorskip("quivalence")
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_qasm(FOUR_T), registry)
    step = lower_encodings(lower_factories(lower_surface_code(injected, registry, distance=3)))
    artifact = tmp_path / "surface-encoder.json"
    step.save(artifact)
    (rule,) = (r for r in step.witness.rules if r.kind == "encoder")

    def plugin(name, limit):
        def check(payload):
            # The rule names a code and no state, so every factory in the code shares it.
            assert payload["source"] == {
                "name": "qstack.encode",
                "inputs": 1,
                "encoding": payload["source"]["encoding"],
            }
            assert payload["source"]["encoding"]["physical_qubits"] == 13
            return dict(quivalence.MatrixVerifier(max_state_qubits=limit).check(payload), backend=name)

        check.supported_rule_kinds = ("encoder",)
        return ExternalRuleBackend(SimpleNamespace(name=name, load=lambda: check))

    report = _check_step(artifact, backends=(plugin("small", 10), plugin("large", 13)), cache=False)
    result = next(item for item in report.rules if item.rule == rule.id)
    assert [(a.backend, a.status) for a in result.attempts] == [
        ("small", "UNSUPPORTED"),
        ("large", "VERIFIED"),
    ]
    assert result.status == "VERIFIED"
    assert "exceeds state limit 10" in result.attempts[0].detail


def test_each_case_is_checked_on_its_own_branch(tmp_path):
    require_backends("pauliverse")
    step = lower_t_injection(compile_qasm(FOUR_T), CallbackRegistry())
    rule = fixup(step)
    assert rule.case_tags == (CaseTag(0, "done", ((0, 0),)), CaseTag(0, "fixup", ((0, 1),)))
    # The four injections are four claims of one rule, checked once.
    assert sum(claim.rule == rule.id for claim in step.witness.claims) == 4
    # Tags describe the claim, so the IR has none.
    assert "outcomes" not in module_text(step.module)

    saved = step.save(tmp_path / "t-injection.json")
    loaded = CompilationResult.load(saved.artifact_path)
    assert fixup(loaded).case_tags == rule.case_tags
    report = _check_step(loaded)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    (verdict,) = (item for item in report.rules if item.rule == rule.id)
    assert verdict.status == "VERIFIED"
    assert {case.label: case.detail for case in verdict.cases} == {
        "done": "keeps the logical action when bit 0 is 0",
        "fixup": "keeps the logical action when bit 0 is 1",
    }
    # Pauliverse cannot run T; Quivalence checks each case's branch with matrices.
    assert {(attempt.backend, attempt.status) for attempt in verdict.attempts} == {
        ("pauliverse", "UNSUPPORTED"),
        ("quivalence", "VERIFIED"),
    }
    # What the selector must return is read off the tags, for a classical check later.
    (obligation,) = verdict.obligations
    assert (obligation.kind, obligation.symbol, obligation.outcomes) == (
        "selector",
        "t_injection.1:correction",
        {"0": "done", "1": "fixup"},
    )
    assert all(kernel.status == "VERIFIED" for kernel in report.kernels)


def _cache_key(step, rule):
    """The semantic cache key of a fixup: its definition and the instrument the verifier projects from it."""
    projected = project_instrument(rule, step.source.module, step.module, step.witness.encoding)
    return rule_id(rule, step.witness.encoding, projected=projected)


def test_cache_reuses_identity_and_whole_fixup_verdicts(tmp_path, monkeypatch, caplog):
    require_backends("pauliverse")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    caplog.set_level(logging.INFO, logger="qstack.verification")
    # The pass checks its step, so the cold check happens here.
    step = lower_t_injection(compile_qasm(FOUR_T), CallbackRegistry())
    key = _cache_key(step, fixup(step))
    cold = step.report
    assert cold.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert f"rule cache miss {key} quivalence" in caplog.text
    with closing(sqlite3.connect(tmp_path / "qstack" / "rule-verdicts.sqlite3")) as db:
        rows = db.execute("SELECT rule_id, backend, backend_version FROM rule_verdicts").fetchall()
    backends = installed_rule_backends()
    assert {(backend, v) for rule, backend, v in rows if rule == key} == {
        (backend.name, backend.version) for backend in backends if backend.name in ("pauliverse", "quivalence")
    }
    identities = {rule.id for rule in step.witness.rules if rule.kind == "identity"}
    assert identities
    assert {(rule, v) for rule, backend, v in rows if backend == "structural"} == {
        (rule, version("qstack")) for rule in identities
    }
    assert len(rows) == len(identities) + 2

    def check_structure(rule, *args, **kwargs):
        assert rule.kind != "identity"
        return check_structural_rule(rule, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("qstack.verification.verifier.check_structural_rule", check_structure)
        patch.setattr(ExternalRuleBackend, "check", lambda *_: pytest.fail("cached backend ran"))
        caplog.clear()
        # A full check, comparing the modules with the artifact, gives the pass's report.
        assert _check_step(step) == cold
        assert f"rule cache hit {key} quivalence" in caplog.text
        assert "rule cache miss" not in caplog.text

    monkeypatch.setattr(t_injection, "SOp", ZOp)
    caplog.clear()
    with pytest.raises(VerificationError) as refused:
        lower_t_injection(compile_qasm(FOUR_T), CallbackRegistry())
    changed = refused.value.result
    # Only a helper's body changed: the rule names the same definition, but the projection, and the key, differ.
    changed_key = _cache_key(changed, fixup(changed))
    assert changed_key != key
    assert f"rule cache miss {changed_key} quivalence" in caplog.text
    assert _check_step(changed).status == "REFUTED"


def _make_mistake(monkeypatch, *, tags=None, cases=None, correction=None):
    """Make the pass emit a mistaken injection."""
    if tags is not None:
        monkeypatch.setattr(t_injection, "_CASE_TAGS", tags)
    if correction is not None:
        monkeypatch.setattr(t_injection, "SOp", correction)
    if cases is not None:
        prepare = t_injection.TInjectionLowering.prepare_run

        def prepare_run(self, module):
            context = prepare(self, module)
            context.data["t_injection_cases"] = {
                label: name for label, name in context.data["t_injection_cases"].items() if label in cases
            }
            return context

        monkeypatch.setattr(t_injection.TInjectionLowering, "prepare_run", prepare_run)


def _lower_four_t():
    return lower_t_injection(compile_qasm(FOUR_T), CallbackRegistry())


def _fixup_verdict(step):
    report = _check_step(step, cache=False)
    (verdict,) = (item for item in report.rules if item.rule == fixup(step).id)
    return report, verdict


@pytest.mark.parametrize(
    "kwargs",
    [{"correction": ZOp}, {"tags": (CaseTag(0, "done", ((0, 1),)), CaseTag(0, "fixup", ((0, 0),)))}],
    ids=["wrong-correction", "swapped-tags"],
)
def test_a_case_that_is_wrong_on_its_branch_is_refuted(kwargs, monkeypatch):
    require_backends("pauliverse")
    _make_mistake(monkeypatch, **kwargs)
    with pytest.raises(VerificationError) as refused:
        _lower_four_t()
    report, verdict = _fixup_verdict(refused.value.result)
    assert report.status == "REFUTED"
    assert (verdict.status, verdict.backend) == ("REFUTED", "quivalence")
    assert verdict.detail.startswith("on measurement outcome")


@pytest.mark.parametrize("cases", [{"done"}, {"done", "fixup"}], ids=["one-case", "untagged-case"])
def test_a_branch_no_case_is_tagged_for_is_unsupported(cases, monkeypatch):
    # The core does not check coverage: every backend declines the branch.
    require_backends("pauliverse")
    _make_mistake(monkeypatch, tags=(CaseTag(0, "done", ((0, 0),)),), cases=cases)
    report, verdict = _fixup_verdict(_lower_four_t())
    assert report.status == "UNSUPPORTED"
    assert verdict.status == "UNSUPPORTED"
    assert {attempt.status for attempt in verdict.attempts} == {"UNSUPPORTED"}
    assert "no case of @t_injection.1:correction is tagged for its bits 1" in {
        attempt.detail for attempt in verdict.attempts
    }
