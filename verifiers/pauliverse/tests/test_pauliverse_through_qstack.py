"""Pauliverse's verdicts on the steps of qstack's stabilizer-code passes."""

from dataclasses import replace

import pytest
import stim

from qstack.compilation import CompilationResult
from qstack.passes import (
    Rep3BitLowering,
    Rep3PhaseLowering,
    SurfaceCodeLowering,
    inject_syndrome_extraction,
    lower_steane,
    lower_surface_code,
)
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.verification import VerificationError, VerificationReport, installed_rule_backends
from qstack.verification.verifier import _check_step
from tests.support import (
    XUnderHadamardBasis,
    XXXUnderPhaseCode,
    logical_one,
    lower_rounds,
    round_verdicts,
    t_factory_steps,
    t_factory_verdict,
    tag_rounds_with,
)


@pytest.mark.parametrize(
    ("lowering", "expected"),
    [
        (Rep3BitLowering, "VERIFIED"),
        (XXXUnderPhaseCode, "REFUTED"),
        (Rep3PhaseLowering, "VERIFIED"),  # its actual X implementation emits ZZZ
        (XUnderHadamardBasis, "REFUTED"),
    ],
)
def test_pauliverse_checks_the_emitted_gate_site(tmp_path, lowering, expected):
    backends = {backend.name: backend for backend in installed_rule_backends()}
    assert backends["pauliverse"].supported_encodings == ("identity", "stabilizer")
    if expected == "REFUTED":
        with pytest.raises(VerificationError) as refused:
            lowering().run(logical_one())
        step = refused.value.result
    else:
        step = lowering().run(logical_one())
    step = step.save(tmp_path / "rep3.json")
    report = _check_step(CompilationResult.load(step.artifact_path))
    assert {rule.kind for rule in step.witness.rules} == {"preparation", "gate", "measurement", "identity"}
    (gate_rule,) = (rule for rule in step.witness.rules if rule.kind == "gate")
    (gate,) = (item for item in report.rules if item.rule == gate_rule.id)
    assert (gate.status, gate.backend, gate.sites) == (expected, "pauliverse", ("main:n1",))
    assert report.status == ("REFUTED" if expected == "REFUTED" else "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS")
    by_kind = {rule.kind: next(item for item in report.rules if item.rule == rule.id) for rule in step.witness.rules}
    if expected == "VERIFIED":
        assert by_kind["preparation"].status == "VERIFIED"
        assert by_kind["measurement"].status == "VERIFIED"
        (decoder,) = by_kind["measurement"].obligations
        assert (decoder.kind, decoder.outcomes) == ("decoder", {})
        assert (decoder.logical_z, decoder.stabilizers) == ("+ZII", ("+ZZI", "+IZZ"))
        assert decoder.preserves_context
    else:
        # The claimed parity is not logical Z of the declared code.
        assert by_kind["measurement"].status == "REFUTED"
        assert "logical Z is not" in by_kind["measurement"].detail
    if lowering is XUnderHadamardBasis:
        assert by_kind["preparation"].status == "REFUTED"


@pytest.mark.parametrize(
    ("lowering", "gates", "expected"),
    [
        (Rep3BitLowering, "h q[0];", "REFUTED"),
        (Rep3BitLowering, "s q[0];", "REFUTED"),
        (Rep3BitLowering, "cx q[0],q[1];", "VERIFIED"),
        (Rep3BitLowering, "cz q[0],q[1];", "VERIFIED"),
        (Rep3PhaseLowering, "h q[0];", "REFUTED"),
        (Rep3PhaseLowering, "cx q[0],q[1];", "REFUTED"),
    ],
)
def test_rep3_classifies_existing_gate_rewrites(lowering, gates, expected):
    source = compile_qasm(f"""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
{gates} measure q[0] -> c[0]; measure q[1] -> c[1];""")
    if expected == "REFUTED":
        with pytest.raises(VerificationError) as refused:
            lowering().run(source)
        step = refused.value.result
    else:
        step = lowering().run(source)
    (gate,) = (rule for rule in step.witness.rules if rule.kind == "gate")
    (result,) = (item for item in _check_step(step).rules if item.rule == gate.id)
    assert (result.status, result.backend) == (expected, "pauliverse")


@pytest.mark.parametrize("gate", ["x q[0];", "h q[0];", "z q[0];", "s q[0];", "cx q[0],q[1];"])
def test_steane_verifies_every_check_round(tmp_path, gate):
    source = lower(parse(f"""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
{gate} measure q[0] -> c[0]; measure q[1] -> c[1];"""))
    step = lower_steane(inject_syndrome_extraction(source), CallbackRegistry())
    report = _check_step(step)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    verdicts = {item.rule: item for item in report.rules}
    assert all(verdicts[rule.id].status == "VERIFIED" for rule in step.witness.rules)
    by_op = {
        rule.source.operations[0].name: verdicts[rule.id] for rule in step.witness.rules if rule.source.operations
    }
    assert by_op[f"cliffords.{gate.split()[0]}"].backend == "pauliverse"

    # Each check has its own claim, whose select runs the destabilizer when the check gives 1.
    rounds = [verdicts[rule.id] for rule in step.witness.rules if rule.kind == "fixup"]
    assert len(rounds) == 6
    for fixup in rounds:
        assert fixup.backend == "pauliverse"
        (selector,) = fixup.obligations
        assert (selector.kind, selector.symbol, selector.outcomes) == (
            "selector",
            "steane.2:fix_check",
            {"0": "done", "1": "fixup"},
        )
        assert {case.label: case.detail for case in fixup.cases} == {
            "done": "keeps the logical action when bit 0 is 0",
            "fixup": "keeps the logical action when bit 0 is 1",
        }
    assert all(kernel.status == "VERIFIED" for kernel in report.kernels)

    # The decoder's obligation is its premise about logical Z, not a table.
    (measurement,) = (verdicts[rule.id] for rule in step.witness.rules if rule.kind == "measurement")
    (decoder,) = measurement.obligations
    assert (decoder.kind, decoder.outcomes, decoder.logical_z) == ("decoder", {}, "+ZZZZZZZ")
    assert decoder.stabilizers == ("+ZZIZZII", "+ZIZZIZI", "+IZZZIIZ")
    report.save(tmp_path / "report.json")
    assert VerificationReport.load(tmp_path / "report.json") == report


@pytest.mark.parametrize("distance", [3, 5, 7])
def test_projected_preparation_verifies_at_every_distance(distance):
    program = compile_qasm("""QSTACKQASM 0.1; include "qstack/cliffords.inc";
        qubit[1] q; bit[1] c; measure q[0] -> c[0];""")
    step = lower_surface_code(program, CallbackRegistry(), distance=distance)
    report = _check_step(step, cache=False)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    (preparation,) = (
        item for item in report.rules if item.rule in {r.id for r in step.witness.rules if r.kind == "preparation"}
    )
    assert (preparation.status, preparation.backend) == ("VERIFIED", "pauliverse")
    # One one-bit select per X check, each with the full table.
    assert len(preparation.obligations) == distance * (distance - 1)
    assert all(obligation.outcomes == {"0": "done", "1": "fixup"} for obligation in preparation.obligations)


@pytest.mark.parametrize(
    "mistake",
    ["swap", "logical"],
    ids=["another-checks-destabilizer", "times-logical-x"],
)
def test_a_wrong_destabilizer_is_refuted_in_preparation(mistake, monkeypatch):
    code = SurfaceCodeLowering(3)
    fixes = list(code.checks.destabilizers)
    first = len(code.checks.z_checks)
    if mistake == "swap":
        fixes[first], fixes[first + 1] = fixes[first + 1], fixes[first]
    else:
        # Logical X commutes with every check, so this flips the same check and also turns zero into one.
        product_ = stim.PauliString(fixes[first]) * stim.PauliString(code.encoding.logical_x)
        fixes[first] = str(product_).replace("_", "I")
    code.__dict__["checks"] = replace(code.checks, destabilizers=tuple(fixes))
    program = compile_qasm("""QSTACKQASM 0.1; include "qstack/cliffords.inc";
        qubit[1] q; bit[1] c; measure q[0] -> c[0];""")
    with pytest.raises(VerificationError) as refused:
        code.run(program)
    step = refused.value.result
    report = _check_step(step, cache=False)
    (preparation,) = (r for r in step.witness.rules if r.kind == "preparation")
    (verdict,) = (item for item in report.rules if item.rule == preparation.id)
    assert report.status == "REFUTED"
    assert verdict.status == "REFUTED"
    assert "prepared state fails signed stabilizer" in verdict.detail


@pytest.mark.parametrize(("distance", "rounds"), [(3, True), (7, False)])
def test_the_t_factory_unfolds_then_encodes_and_both_steps_verify(distance, rounds):
    # At d = 7 every extraction is 84 check claims, so the large code runs without them.
    factory_step, encoder_step = t_factory_steps(distance, rounds)
    assert t_factory_verdict(factory_step, "unfold") == ("VERIFIED", "VERIFIED", "structural")
    assert t_factory_verdict(encoder_step, "encoder") == ("VERIFIED", "VERIFIED", "pauliverse")


def test_a_round_whose_select_is_not_tagged_is_unsupported(monkeypatch):
    tag_rounds_with(monkeypatch, ())
    report, rounds = round_verdicts(lower_rounds())
    assert report.status == "UNSUPPORTED"
    assert {item.status for item in rounds} == {"UNSUPPORTED"}
    assert all("no case of @rep3_bit.2:fix_check is tagged for its bits 0" in item.detail for item in rounds)
