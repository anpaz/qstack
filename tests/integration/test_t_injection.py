from dataclasses import replace

import pytest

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
from qstack.verification import installed_rule_backends, verify
from qstack.verification.model import CaseTag
from qstack.verification.rules import check_structural_rule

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
    assert verify(step).status == "VERIFIED"


def test_each_case_is_checked_on_its_own_branch(tmp_path):
    _require_backends()
    step = lower_t_injection(compile_qasm(_FOUR_T), CallbackRegistry())
    rule = _fixup(step)
    assert rule.case_tags == (CaseTag("0", outcomes=((0, 0),)), CaseTag("1", outcomes=((0, 1),)))
    # The four injections are four claims of one rule, checked once.
    assert sum(claim.rule == rule.id for claim in step.witness.claims) == 4
    # Tags describe the claim, so the IR has none.
    assert "outcomes" not in module_text(step.module)

    saved = step.save(tmp_path / "t-injection.json")
    loaded = CompilationResult.load(saved.artifact_path)
    assert _fixup(loaded).case_tags == rule.case_tags
    report = verify(loaded)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    (verdict,) = (item for item in report.rules if item.rule == rule.id)
    assert verdict.status == "VERIFIED"
    assert {case.label: case.detail for case in verdict.cases} == {
        "0": "keeps the logical action when bit 0 is 0",
        "1": "keeps the logical action when bit 0 is 1",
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
        {"0": "0", "1": "1"},
    )
    assert all(kernel.status == "VERIFIED" for kernel in report.kernels)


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
    report = verify(step)
    (verdict,) = (item for item in report.rules if item.cases)
    return report, verdict


@pytest.mark.parametrize(
    ("kwargs", "refuted"),
    [
        ({"correction": ZOp}, {"1"}),
        ({"tags": (CaseTag("0", outcomes=((0, 1),)), CaseTag("1", outcomes=((0, 0),)))}, {"0", "1"}),
    ],
    ids=["wrong-correction", "swapped-tags"],
)
def test_a_case_that_is_wrong_on_its_branch_is_refuted(kwargs, refuted, monkeypatch):
    _require_backends()
    report, verdict = _mistake(monkeypatch, **kwargs)
    assert report.status == "REFUTED"
    assert verdict.status == "REFUTED"
    assert {case.label for case in verdict.cases if case.status == "REFUTED"} == refuted
    assert all(
        case.detail.startswith("does not keep the logical action when bit 0 is")
        for case in verdict.cases
        if case.status == "REFUTED"
    )


def test_a_branch_no_case_claims_is_refuted(monkeypatch):
    _require_backends()
    report, verdict = _mistake(monkeypatch, tags=(CaseTag("0", outcomes=((0, 0),)),), cases={"0"})
    assert report.status == "REFUTED"
    assert verdict.status == "REFUTED"
    assert verdict.detail == "no case claims the branch where the select's bits are 1"
    # The one case is still right on its own branch.
    assert [case.status for case in verdict.cases] == ["VERIFIED"]


def test_a_default_covers_the_branch_the_tags_leave(monkeypatch):
    _require_backends()
    report, verdict = _mistake(monkeypatch, tags=(CaseTag("0", outcomes=((0, 0),)),))
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert {case.label: case.detail for case in verdict.cases} == {
        "0": "keeps the logical action when bit 0 is 0",
        "1": "keeps the logical action on every branch no other case claims",
    }
    (obligation,) = verdict.obligations
    assert obligation.outcomes == {"0": "0", "1": "1"}


def test_only_a_fixup_rule_tags_select_cases():
    source = compile_qasm(_FOUR_T)
    step = lower_t_injection(source, CallbackRegistry())
    identity = next(rule for rule in step.witness.rules if rule.kind == "identity")
    tagged = replace(identity, case_tags=(CaseTag("0"),))
    verdict = check_structural_rule(tagged, source, step.module, step.witness.encoding)
    assert verdict.status == "REFUTED"
    assert verdict.detail == "only a fixup rule tags the cases of a select"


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

    report = verify(step)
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
    assert verify(injected).status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    # The select, the recursive call and main's call each reach the selector
    # through @prepare_one; both calls are claims of one identity rule.
    kinds = {rule.id: rule.kind for rule in injected.witness.rules}
    names = {rule.id: rule.source.operations[0].name for rule in injected.witness.rules}
    copied = [claim for claim in injected.witness.claims if names[claim.rule] in ("qstack.call", "qstack.select")]
    assert len(copied) == 3 and {kinds[claim.rule] for claim in copied} == {"identity"}

    encoded = lower_steane(inject_syndrome_extraction(injected), registry)
    assert verify(encoded).status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
