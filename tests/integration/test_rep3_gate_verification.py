import json

import pytest

from qstack.compilation import CompilationResult
from qstack.passes import Rep3BitLowering, lower_rep3_bit
from qstack.runtime import CallbackRegistry
from qstack.verification.verifier import _check_step
from tests.support import XUnderHadamardBasis, logical_one


@pytest.mark.parametrize("lowering", [Rep3BitLowering, XUnderHadamardBasis])
def test_encoded_gate_skips_a_legacy_backend(tmp_path, lowering, no_installed_backends):
    class LegacyBackend:
        name = "legacy"

        def check(self, rule):
            pytest.fail("an identity-only backend received a stabilizer rule")

    step = lowering().run(logical_one()).save(tmp_path / "rep3.json")
    report = _check_step(step, backends=(LegacyBackend(),))
    (gate_rule,) = (rule for rule in step.witness.rules if rule.kind == "gate")
    (gate,) = (item for item in report.rules if item.rule == gate_rule.id)
    assert gate.status == "UNSUPPORTED"
    assert gate.backend == "none"
    assert "no configured rule backend supports stabilizer" in gate.detail


def test_same_width_encoding_cannot_claim_a_gate_as_identity(tmp_path, no_installed_backends):
    step = XUnderHadamardBasis().run(logical_one()).save(tmp_path / "step.json")
    data = json.loads(step.artifact_path.read_text())
    gate = next(rule for rule in data["witness"]["rules"] if rule["kind"] == "gate")
    assert gate["source"] == gate["target"]
    gate["kind"] = "identity"
    step.artifact_path.write_text(json.dumps(data))
    report = _check_step(CompilationResult.load(step.artifact_path), backends=())
    (gate_result,) = (item for item in report.rules if item.rule == gate["id"])
    assert gate_result.status == "REFUTED"
    assert "requires a semantic rule or widening" in gate_result.detail


def test_incomplete_bundle_is_rejected_before_gate_check(tmp_path):
    result = lower_rep3_bit(logical_one(), CallbackRegistry()).save(tmp_path / "step.json")
    assert _check_step(result, backends=()).status == "UNSUPPORTED"
    data = json.loads(result.artifact_path.read_text())
    edge = next(e for e in data["witness"]["edges"] if len(e["target"]) == 3)
    edge["target"].pop()
    result.artifact_path.write_text(json.dumps(data))
    report = _check_step(CompilationResult.load(result.artifact_path), backends=())
    assert report.status == "REFUTED"
    assert "edge types differ" in report.detail
