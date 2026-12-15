"""Every pass checks its step; ``verify`` checks again what is not settled, from scratch."""

import logging
from dataclasses import replace

import pytest

from qstack import compilation
from qstack.compilation import CompilationResult
from qstack.passes import lower_cliffords_to_atoms, optimize_cliffords
from qstack.runtime import Machine
from qstack.dialect.core import KernelOp
from xdsl.dialects.builtin import StringAttr
from qstack.surface import compile_qasm
from qstack.verification import CheckedCompilation, VerificationError, generate_docket, verify
from qstack.verification import verifier
from tests.support import UnitaryBackend

# H H cancels, so the program always measures 0.
_HH = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
h q[0]; h q[0]; measure q[0] -> c[0];"""

# H T^4 H = H Z H = X, so the program always measures 1.
_FOUR_T = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; t q[0]; t q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""

# Lowered to atoms, H and S each need a rule backend.
_HS = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
h q[0]; s q[0]; measure q[0] -> c[0];"""


@pytest.fixture(autouse=True)
def _unitary_backend(monkeypatch):
    """Check with the tests' own small backend, as if it were the one installed."""
    monkeypatch.setattr(verifier, "installed_rule_backends", lambda: (UnitaryBackend(),))


@pytest.fixture
def checked_steps(monkeypatch):
    """Record the module of every step the verifier checks."""
    seen = []
    check = verifier._check_step

    def counting(step, **options):
        seen.append(step.module)
        return check(step, **options)

    monkeypatch.setattr(verifier, "_check_step", counting)
    return seen


class _Delegate:
    """A backend that passes chosen rules to another one and declines the rest."""

    def __init__(self, backend, accepts=lambda rule: True):
        self.backend, self.accepts, self.asked = backend, accepts, []

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def check(self, rule):
        self.asked.append(rule.id)
        if not self.accepts(rule):
            return verifier.RuleResult(rule.id, self.name, "UNSUPPORTED", "declined for the test")
        return self.backend.check(rule)


def test_every_pass_returns_a_checked_result(checked_steps):
    optimized = optimize_cliffords(compile_qasm(_HH))
    atoms = lower_cliffords_to_atoms(optimized)

    assert isinstance(optimized, CheckedCompilation) and isinstance(atoms, CheckedCompilation)
    assert checked_steps == [optimized.module, atoms.module]
    assert [report.status for report in atoms.reports] == ["VERIFIED", "VERIFIED"]
    assert atoms.reports[0] is optimized.report and atoms.report is atoms.reports[-1]
    assert atoms.status == "VERIFIED" and atoms.obligations == ()
    assert verify(atoms) is atoms and checked_steps == [optimized.module, atoms.module]
    assert {tuple(Machine(num_qubits=1).single_shot(atoms)) for _ in range(10)} == {(0,)}


def test_a_pass_prints_each_module_once_and_parses_nothing(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("in-memory compilation or verification performed an extra IR round trip")

    printed = []
    module_text = compilation.module_text

    def counting(module):
        printed.append(module)
        return module_text(module)

    source = compile_qasm(_HH)
    with monkeypatch.context() as patch:
        patch.setattr(compilation.tempfile, "mkstemp", unexpected)
        patch.setattr(compilation, "module_text", counting)
        patch.setattr(verifier, "parse_module", unexpected)
        patch.setattr(verifier, "module_text", unexpected)
        step = optimize_cliffords(source)

    assert printed == [source, step.module]
    assert step.artifact_path is step.report.artifact_path is None
    saved = step.save(tmp_path / "step.json")
    assert saved.artifact_path == tmp_path / "step.json" and verify(saved) is saved
    reloaded = verify(CompilationResult.load(saved.artifact_path))
    assert replace(reloaded.report, artifact_path=None) == step.report


def test_compiling_from_a_checked_result_checks_only_the_new_step(checked_steps):
    optimized = optimize_cliffords(compile_qasm(_HH))
    checked_steps.clear()

    atoms = lower_cliffords_to_atoms(optimized)

    assert checked_steps == [atoms.module]
    assert atoms.reports[0] is optimized.report


def test_a_program_never_compiled_is_its_own_source():
    checked = verify(CompilationResult.from_module(compile_qasm(_HH)))

    assert (checked.reports, checked.report, checked.status) == ((), None, "VERIFIED")


def test_the_status_is_the_weakest_along_the_chain(no_installed_backends):
    # Without a backend, cancelling H H is unsupported; the atoms step after it has only identity rules.
    atoms = lower_cliffords_to_atoms(optimize_cliffords(compile_qasm(_HH)))

    assert [report.status for report in atoms.reports] == ["UNSUPPORTED", "VERIFIED"]
    assert atoms.status == "UNSUPPORTED"


def test_without_backends_a_pass_returns_an_unsupported_result(no_installed_backends):
    step = lower_cliffords_to_atoms(compile_qasm(_HS))

    assert isinstance(step, CheckedCompilation)
    assert step.status == step.report.status == "UNSUPPORTED"
    assert verify(step).status == "UNSUPPORTED"


def test_verify_tries_new_backends_on_what_is_unsupported(no_installed_backends, checked_steps):
    first = optimize_cliffords(compile_qasm(_HS))
    step = lower_cliffords_to_atoms(first)
    assert [report.status for report in step.reports] == ["VERIFIED", "UNSUPPORTED"]
    checked_steps.clear()

    upgraded = verify(step, backends=no_installed_backends)

    # The settled first step keeps its report; the unsupported one is checked again.
    assert checked_steps == [step.module]
    assert upgraded.reports[0] is step.reports[0]
    assert upgraded.status == "VERIFIED"
    assert verify(upgraded, backends=()) is upgraded


def test_verify_keeps_rules_a_backend_verified_before(no_installed_backends):
    step = lower_cliffords_to_atoms(compile_qasm(_HS))
    backend = no_installed_backends[0]
    first_rule = []

    def only_the_first(rule):
        first_rule[:] = first_rule or [rule.id]
        return rule.id == first_rule[0]

    partial = verify(step, backends=(_Delegate(backend, only_the_first),), cache=False)
    verified = {
        item.rule for item in partial.report.rules if item.backend != "structural" and item.status == "VERIFIED"
    }
    assert partial.status == "UNSUPPORTED" and verified == {first_rule[0]}

    second = _Delegate(backend)
    upgraded = verify(partial, backends=(second,), cache=False)

    assert upgraded.status == "VERIFIED"
    assert first_rule[0] not in second.asked and second.asked


def test_verify_checks_an_unsupported_result_from_scratch(no_installed_backends):
    step = lower_cliffords_to_atoms(compile_qasm(_HS))
    main = next(op for op in step.module.body.ops if isinstance(op, KernelOp))
    main.attributes["marker"] = StringAttr("edited after compiling")

    with pytest.raises(VerificationError) as error:
        verify(step, backends=no_installed_backends)

    assert "result module differs" in error.value.report.detail
    assert error.value.result.module is step.module


def test_a_refuted_step_raises_with_its_report():
    first = optimize_cliffords(compile_qasm(_HH))
    second = lower_cliffords_to_atoms(first)
    forged = replace(second, witness=first.witness)

    with pytest.raises(VerificationError) as error:
        verify(forged)

    assert error.value.report.status == "REFUTED"
    assert "witness differs" in error.value.report.detail
    refuted = error.value.result
    assert isinstance(refuted, CheckedCompilation) and refuted.module is forged.module
    assert refuted.report is error.value.report and refuted.status == "REFUTED"
    assert refuted.reports[0] is first.report


def test_a_refuted_step_stays_refuted(tmp_path, monkeypatch):
    first = optimize_cliffords(compile_qasm(_HH))
    second = lower_cliffords_to_atoms(first)
    with pytest.raises(VerificationError) as error:
        verify(replace(second, witness=first.witness))
    refuted = error.value.result

    def no_check(*args, **kwargs):
        raise AssertionError("the verifier checked a refuted step again")

    monkeypatch.setattr(verifier, "_check_step", no_check)
    # Verifying it again, or compiling from it, raises its report again.
    for compile_or_verify in (verify, lower_cliffords_to_atoms):
        with pytest.raises(VerificationError) as again:
            compile_or_verify(refuted)
        assert again.value.report is refuted.report


def test_verify_takes_no_saved_step(tmp_path):
    step = optimize_cliffords(compile_qasm(_HH)).save(tmp_path / "step.json")

    with pytest.raises(TypeError):
        verify(step.artifact_path)


def test_the_docket_renders_the_report_of_a_pass_without_checking(tmp_path, monkeypatch):
    step = optimize_cliffords(compile_qasm(_HH))

    def no_check(*args, **kwargs):
        raise AssertionError("the docket checked the step again")

    monkeypatch.setattr(verifier, "_check_step", no_check)
    generate_docket(step, tmp_path / "docket.html")
    assert "<strong>Step verdict</strong>" in (tmp_path / "docket.html").read_text()
    with pytest.raises(ValueError, match="never verifies"):
        generate_docket(CompilationResult.load(step.save(tmp_path / "step.json").artifact_path), tmp_path / "d.html")


def test_each_pass_logs_its_verdict_and_timings(caplog, no_installed_backends):
    caplog.set_level(logging.INFO, logger="qstack.passes")

    lower_cliffords_to_atoms(optimize_cliffords(compile_qasm(_HS)))

    lines = [record.getMessage() for record in caplog.records if record.name == "qstack.passes"]
    assert [line.split()[:2] for line in lines] == [
        ["qstack.clifford-peephole", "VERIFIED"],
        ["qstack.cliffords-to-atoms", "UNSUPPORTED"],
    ]
    assert all("compile" in line and "verify" in line for line in lines)
    assert lines[1].endswith("(one or more rules could not be checked)")
