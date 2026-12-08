import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from importlib.metadata import version

import pytest
from xdsl.dialects.builtin import StringAttr

from qstack.compilation import CompilationResult, module_text, parse_module
from qstack.dialect.cliffords import ZOp
from qstack.dialect.core import KernelOp, SelectorOp
from qstack.dialect.magic import TOp, TStateOp
from qstack.dialect.qec import FactoryOp
from qstack.passes import PassError, inject_syndrome_extraction, lower_steane, lower_t_injection
from qstack.passes import t_injection
from qstack.runtime import CallbackRegistry, Machine
from qstack.runtime.analysis import check_stim_compatible
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends
from qstack.verification.model import CaseTag, PatternOp, ValueRef
from qstack.verification.plugins import ExternalRuleBackend
from qstack.verification.rules import check_structural_rule, rule_id
from qstack.verification.verifier import _check_step

# H T^4 H = H Z H = X, so the program always measures 1.
_FOUR_T = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; t q[0]; t q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""


# A T inside a kernel that main calls.
_ROTATE = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
def rotate(qubit q) { h q; t q; }
qubit[1] q; bit[1] c;
rotate(q[0]); measure q[0] -> c[0];"""

# A T inside a kernel that calls itself through a select.
_PREPARE_ONE = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
extern selector repeat_until_one(bit) -> int;
def prepare_one(qubit q) {
  h q; t q; h q;
  qubit[1] ancilla;
  bit m;
  cx q, ancilla[0];
  measure ancilla[0] -> m;
  switch (repeat_until_one(m)) {
    case 0 { }
    case 1 { prepare_one(q); }
  }
}
qubit[1] q; bit[1] c;
prepare_one(q[0]); measure q[0] -> c[0];"""


def _require_backends():
    names = {backend.name for backend in installed_rule_backends()}
    if not {"pauliverse", "quivalence"} <= names:
        pytest.skip("install ./verifiers/pauliverse and ./verifiers/quivalence")


def _fixup(step):
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "fixup")
    return rule


def test_t_gates_run_before_and_after_injection():
    source = compile_qasm(_FOUR_T)
    text = module_text(source)
    assert module_text(parse_module(text)) == text
    assert not check_stim_compatible(source).ok
    assert {tuple(Machine(num_qubits=1).single_shot(source)) for _ in range(20)} == {(1,)}

    registry = CallbackRegistry()
    step = lower_t_injection(source, registry)
    ops = tuple(step.module.walk())
    assert not any(isinstance(op, TOp) for op in ops)
    assert sum(isinstance(op, TStateOp) for op in ops) == 4
    assert not check_stim_compatible(step.module).ok
    assert module_text(parse_module(module_text(step.module))) == module_text(step.module)
    # Each injection measures a random outcome, and the correction makes the result the same.
    assert {tuple(Machine(num_qubits=2, registry=registry).single_shot(step)) for _ in range(40)} == {(1,)}


def test_a_program_without_t_gates_gains_nothing():
    source = compile_qasm("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; h q[0]; measure q[0] -> c[0];""")
    step = lower_t_injection(source, CallbackRegistry())
    assert not any(isinstance(op, SelectorOp) for op in step.module.body.ops)
    assert [op.sym_name.data for op in step.module.body.ops if isinstance(op, KernelOp)] == ["main"]
    assert _check_step(step).status == "VERIFIED"


def test_each_case_is_checked_on_its_own_branch(tmp_path):
    _require_backends()
    step = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
    rule = _fixup(step)
    assert rule.case_tags == (CaseTag(0, "done", ((0, 0),)), CaseTag(0, "fixup", ((0, 1),)))
    # The four injections are four claims of one rule, checked once.
    assert sum(claim.rule == rule.id for claim in step.witness.claims) == 4
    # Tags describe the claim, so the IR has none.
    assert "outcomes" not in module_text(step.module)

    saved = step.save(tmp_path / "t-injection.json")
    loaded = CompilationResult.load(saved.artifact_path)
    assert _fixup(loaded).case_tags == rule.case_tags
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


def test_cache_reuses_identity_and_whole_fixup_verdicts(tmp_path, monkeypatch, caplog):
    _require_backends()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    caplog.set_level(logging.INFO, logger="qstack.verification")
    step = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
    fixup = _fixup(step)
    cold = _check_step(step)
    assert cold.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert f"rule cache miss {fixup.id} quivalence" in caplog.text
    with closing(sqlite3.connect(tmp_path / "qstack" / "rule-verdicts.sqlite3")) as db:
        rows = db.execute("SELECT rule_id, backend, backend_version FROM rule_verdicts").fetchall()
    backends = installed_rule_backends()
    assert {(backend, v) for rule, backend, v in rows if rule == fixup.id} == {
        (backend.name, backend.version) for backend in backends if backend.name in ("pauliverse", "quivalence")
    }
    identities = {rule.id for rule in step.witness.rules if rule.kind == "identity"}
    assert identities
    assert {(rule, v) for rule, backend, v in rows if backend == "structural"} == {
        (rule, version("qstack")) for rule in identities
    }
    assert len(rows) == len(identities) + 2

    def check_structure(rule, *args):
        assert rule.kind != "identity"
        return check_structural_rule(rule, *args)

    with monkeypatch.context() as patch:
        patch.setattr("qstack.verification.verifier.check_structural_rule", check_structure)
        patch.setattr(ExternalRuleBackend, "check", lambda *_: pytest.fail("cached backend ran"))
        caplog.clear()
        assert _check_step(step) == cold
        assert f"rule cache hit {fixup.id} quivalence" in caplog.text
        assert "rule cache miss" not in caplog.text

    monkeypatch.setattr(t_injection, "SOp", ZOp)
    changed = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
    assert _fixup(changed).id != fixup.id
    caplog.clear()
    assert _check_step(changed).status == "REFUTED"
    assert f"rule cache miss {_fixup(changed).id} quivalence" in caplog.text


def test_fixup_ids_are_independent_of_site_order(monkeypatch):
    # Two distinct target patterns have the same projection because the select's
    # annotation is part of the witness but has no effect on the backend input.
    inject = t_injection.TInjectionLowering._inject

    def compile_with_annotations(labels):
        annotations = iter(labels)

        def annotated_injection(self, source, qubit, context):
            replacement = inject(self, source, qubit, context)
            select = replacement.target_operations[-1]
            select.attributes["annotation"] = StringAttr(next(annotations))
            return replacement

        monkeypatch.setattr(t_injection.TInjectionLowering, "_inject", annotated_injection)
        step = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
        return {rule.target: rule.id for rule in step.witness.rules if rule.kind == "fixup"}

    first = compile_with_annotations(("a", "b", "a", "b"))
    assert len(set(first.values())) == 2
    assert compile_with_annotations(("b", "a", "b", "a")) == first


def test_fixup_id_includes_a_nested_helper_body():
    source = compile_qasm(_FOUR_T)
    step = lower_t_injection(source, CallbackRegistry())
    rule = _fixup(step)
    # The fixup calls outer, which calls inner. Only inner's gate changes.
    target = rule.target
    call = PatternOp("qstack.call", target.outputs, target.inputs, properties=(("callee", "@outer"),))
    rule = replace(
        rule,
        target=replace(
            target, operations=(*target.operations, call), outputs=(ValueRef("result", len(target.operations), 0),)
        ),
    )

    def projected_id(gate):
        helpers = compile_qasm(f"""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
def inner(qubit q) {{ {gate} q; }}
def outer(qubit q) {{ inner(q); }}
qubit[1] q; bit[1] c; outer(q[0]); measure q[0] -> c[0];""")
        module = step.module.clone()
        for kernel in helpers.body.ops:
            if isinstance(kernel, KernelOp) and kernel.sym_name.data in ("outer", "inner"):
                module.body.block.add_op(kernel.clone())
        return rule_id(rule, source, module, step.witness.encoding)

    assert projected_id("h") != projected_id("x")


def _mistake(monkeypatch, *, tags=None, cases=None, correction=None):
    """Make the pass emit a mistaken injection, then verify it."""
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
    step = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
    report = _check_step(step, cache=False)
    (verdict,) = (item for item in report.rules if item.rule == _fixup(step).id)
    return report, verdict


@pytest.mark.parametrize(
    "kwargs",
    [{"correction": ZOp}, {"tags": (CaseTag(0, "done", ((0, 1),)), CaseTag(0, "fixup", ((0, 0),)))}],
    ids=["wrong-correction", "swapped-tags"],
)
def test_a_case_that_is_wrong_on_its_branch_is_refuted(kwargs, monkeypatch):
    _require_backends()
    report, verdict = _mistake(monkeypatch, **kwargs)
    assert report.status == "REFUTED"
    assert (verdict.status, verdict.backend) == ("REFUTED", "quivalence")
    assert verdict.detail.startswith("on measurement outcome")


@pytest.mark.parametrize("cases", [{"done"}, {"done", "fixup"}], ids=["one-case", "untagged-case"])
def test_a_branch_no_case_is_tagged_for_is_unsupported(cases, monkeypatch):
    # The core does not check coverage: every backend declines the branch.
    _require_backends()
    report, verdict = _mistake(monkeypatch, tags=(CaseTag(0, "done", ((0, 0),)),), cases=cases)
    assert report.status == "UNSUPPORTED"
    assert verdict.status == "UNSUPPORTED"
    assert {attempt.status for attempt in verdict.attempts} == {"UNSUPPORTED"}
    assert "no case of @t_injection.1:correction is tagged for its bits 1" in {
        attempt.detail for attempt in verdict.attempts
    }


@pytest.mark.parametrize(
    ("tags", "message"),
    [
        ((CaseTag(0, "done", ()), CaseTag(0, "fixup", ((0, 1),))), "claim the same value"),
        ((CaseTag(1, "done", ((0, 0),)),), "names select 1, but the rule has 1"),
        ((CaseTag(0, "2", ((0, 0),)),), "does not name a case of select 0"),
        ((CaseTag(0, "done", ((1, 0),)),), "assumes outcomes select 0 cannot have"),
    ],
    ids=["overlap", "no-such-select", "no-such-case", "no-such-bit"],
)
def test_a_malformed_tag_is_refuted(tags, message):
    source = compile_qasm(_FOUR_T)
    step = lower_t_injection(source, CallbackRegistry())
    forged = replace(_fixup(step), case_tags=tags)
    verdict = check_structural_rule(forged, source, step.module, step.witness.encoding)
    assert verdict.status == "REFUTED"
    assert message in verdict.detail


def test_only_a_preparation_or_a_fixup_rule_tags_select_cases():
    source = compile_qasm(_FOUR_T)
    step = lower_t_injection(source, CallbackRegistry())
    identity = next(rule for rule in step.witness.rules if rule.kind == "identity")
    tagged = replace(identity, case_tags=(CaseTag(0, "done", ()),))
    verdict = check_structural_rule(tagged, source, step.module, step.witness.encoding)
    assert verdict.status == "REFUTED"
    assert verdict.detail == "only a preparation or a fixup rule tags the cases of a select"


def test_steane_after_injection_encodes_the_magic_states():
    _require_backends()
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_qasm(_FOUR_T), registry)
    step = lower_steane(injected, registry)
    text = module_text(step.module)
    assert module_text(parse_module(text)) == text
    encoded = [op for op in step.module.walk() if isinstance(op, FactoryOp)]
    assert len(encoded) == 4
    assert all(op.preparation.data == "magic.t_state" and len(op.results) == 7 for op in encoded)
    assert all(op.encoding == step.witness.encoding for op in encoded)

    report = _check_step(step)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    (widening,) = (rule for rule in step.witness.rules if rule.source.operations[0].name == "magic.t_state")
    (verdict,) = (item for item in report.rules if item.rule == widening.id)
    assert (verdict.status, verdict.detail) == ("VERIFIED", "preparation encoded under the step's encoding")

    # A target that names another preparation, or another code, is refuted.
    (op,) = widening.target.operations
    for name, value in (("preparation", '"magic.t"'), ("logical_z", '"-ZZZZZZZ"')):
        properties = tuple(sorted({**dict(op.properties), name: value}.items()))
        forged = replace(widening, target=replace(widening.target, operations=(replace(op, properties=properties),)))
        checked = check_structural_rule(forged, injected.module, step.module, step.witness.encoding)
        assert checked.status == "REFUTED"

    # Each magic state is prepared encoded, so the program still always measures 1.
    assert {tuple(Machine(num_qubits=14, registry=registry).single_shot(step)) for _ in range(5)} == {(1,)}


def test_a_factory_is_not_encoded_again():
    registry = CallbackRegistry()
    step = lower_steane(lower_t_injection(compile_qasm(_FOUR_T), registry), registry)
    with pytest.raises(PassError, match="qec.factory: its state is already encoded"):
        lower_steane(step, registry)


def test_a_call_whose_callee_gains_the_selector_is_an_identity():
    step = lower_t_injection(compile_qasm(_ROTATE), CallbackRegistry())
    # @rotate now reaches the injection's selector, a callback source the pass
    # introduces.  Only the select that invokes it lists it; the call that
    # reaches it through @rotate does not, so the call is copied as it is.
    (call,) = (rule for rule in step.witness.rules if rule.source.operations[0].name == "qstack.call")
    assert (call.kind, call.target) == ("identity", call.source)
    (select,) = (op for op in _fixup(step).target.operations if op.name == "qstack.select")
    assert select.hosts == ("t_injection.1",)


def test_a_t_in_a_recursive_kernel_verifies_through_steane():
    _require_backends()
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_qasm(_PREPARE_ONE), registry)
    assert _check_step(injected).status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    # The select, the recursive call and main's call each reach the selector
    # through @prepare_one; both calls are claims of one identity rule.
    kinds = {rule.id: rule.kind for rule in injected.witness.rules}
    names = {rule.id: rule.source.operations[0].name for rule in injected.witness.rules}
    copied = [claim for claim in injected.witness.claims if names[claim.rule] in ("qstack.call", "qstack.select")]
    assert len(copied) == 3 and {kinds[claim.rule] for claim in copied} == {"identity"}

    encoded = lower_steane(inject_syndrome_extraction(injected), registry)
    assert _check_step(encoded).status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
