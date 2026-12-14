"""``verify`` checks every step of a compilation and returns a result to compile further or run."""

from dataclasses import replace

import pytest

from qstack import compilation
from qstack.compilation import CompilationResult
from qstack.passes import lower_cliffords_to_atoms, lower_t_injection, optimize_cliffords
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import (
    CheckedCompilation,
    VerificationError,
    generate_docket,
    installed_rule_backends,
    verify,
)
from qstack.verification import docket, verifier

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


@pytest.fixture(autouse=True)
def _require_backends():
    names = {backend.name for backend in installed_rule_backends()}
    if not {"pauliverse", "quivalence"} <= names:
        pytest.skip("install ./verifiers/pauliverse and ./verifiers/quivalence")


@pytest.fixture
def checked_steps(monkeypatch):
    """Record every step the verifier checks."""
    seen = []
    check = verifier._check_step

    def counting(step, **options):
        seen.append(step)
        return check(step, **options)

    monkeypatch.setattr(verifier, "_check_step", counting)
    return seen


def test_verify_checks_every_step_and_returns_a_result_to_run(checked_steps):
    optimized = optimize_cliffords(compile_qasm(_HH))
    atoms = lower_cliffords_to_atoms(optimized)

    checked = verify(atoms)

    assert isinstance(checked, CheckedCompilation)
    assert checked_steps == [optimized, atoms]
    assert [report.status for report in checked.reports] == ["VERIFIED", "VERIFIED"]
    assert checked.report is checked.reports[-1]
    assert checked.status == "VERIFIED" and checked.obligations == ()
    assert (checked.module, checked.witness, checked.artifact_path) == (
        atoms.module,
        atoms.witness,
        atoms.artifact_path,
    )
    assert {tuple(Machine(num_qubits=1).single_shot(checked)) for _ in range(10)} == {(0,)}


def test_step_stays_in_memory_until_explicitly_saved(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("in-memory compilation or verification performed an extra IR round trip")

    with monkeypatch.context() as patch:
        patch.setattr(compilation.tempfile, "mkstemp", unexpected)
        patch.setattr(verifier, "parse_module", unexpected)
        patch.setattr(compilation, "module_text", unexpected)
        step = optimize_cliffords(compile_qasm(_HH))
        checked = verify(step, cache=False)

    assert checked.artifact_path is checked.report.artifact_path is None
    saved = checked.save(tmp_path / "step.json")
    assert saved.artifact_path == tmp_path / "step.json"
    reloaded = verify(CompilationResult.load(saved.artifact_path), cache=False)
    assert replace(reloaded.report, artifact_path=None) == checked.report


def test_compiling_from_a_checked_result_checks_only_the_new_step(checked_steps):
    optimized = verify(optimize_cliffords(compile_qasm(_HH)))
    atoms = lower_cliffords_to_atoms(optimized)
    checked_steps.clear()

    checked = verify(atoms)

    assert checked_steps == [atoms]
    assert checked.reports[0] is optimized.report
    assert verify(checked) is checked


def test_a_program_never_compiled_is_its_own_source():
    checked = verify(CompilationResult.from_module(compile_qasm(_HH)))

    assert (checked.reports, checked.report, checked.status) == ((), None, "VERIFIED")


def test_the_status_is_the_weakest_along_the_chain():
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_qasm(_FOUR_T), registry)
    atoms = lower_cliffords_to_atoms(injected)

    checked = verify(atoms)

    assert [report.status for report in checked.reports] == ["VERIFIED_MODULO_CLASSICAL_OBLIGATIONS", "VERIFIED"]
    assert checked.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert [obligation.kind for obligation in checked.obligations] == ["selector"]


def test_a_step_that_cannot_be_checked_does_not_raise():
    checked = verify(optimize_cliffords(compile_qasm(_HH)), backends=())

    assert checked.status == checked.report.status == "UNSUPPORTED"


def test_a_refuted_step_raises_with_its_report():
    first = optimize_cliffords(compile_qasm(_HH))
    second = lower_cliffords_to_atoms(first)
    forged = replace(second, witness=first.witness)

    with pytest.raises(VerificationError) as error:
        verify(forged)

    assert error.value.report.status == "REFUTED"
    assert "witness differs" in error.value.report.detail


def test_verify_takes_no_saved_step(tmp_path):
    step = optimize_cliffords(compile_qasm(_HH)).save(tmp_path / "step.json")

    with pytest.raises(TypeError):
        verify(step.artifact_path)


def test_the_docket_reuses_the_report_of_a_checked_result(tmp_path, monkeypatch):
    checked = verify(optimize_cliffords(compile_qasm(_HH)))

    def no_check(*args, **kwargs):
        raise AssertionError("the docket checked the step again")

    monkeypatch.setattr(docket, "_check_step", no_check)
    assert generate_docket(checked, tmp_path / "docket.html") is checked.report
