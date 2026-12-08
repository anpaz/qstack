import json

import pytest

from qstack.compilation import CompilationResult
from qstack.encoding import Encoding
from qstack.passes import Rep3BitLowering, Rep3PhaseLowering, lower_rep3_bit
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends
from qstack.verification.model import DecoderPremise
from qstack.verification.verifier import _check_step


def logical_one():
    return compile_qasm("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
x q[0]; measure q[0] -> c[0];""")


class XXXUnderPhaseCode(Rep3BitLowering):
    """Keep the physical X gates identical, change only the declared code.

    Its measurement cannot read the code's logical Z, so it states the premise
    of the bit code it copies, which the verifier refutes.
    """

    encoding = Rep3PhaseLowering.encoding

    def decoder_premise(self, group, operations):
        return DecoderPremise("+ZII", ("+ZZI", "+IZZ"))


class XUnderHadamardBasis(Rep3BitLowering):
    """Emit the same X on the one physical qubit of an H-basis encoding."""

    encoding = Encoding(1, (), "+Z", "+X")

    def decoder_premise(self, group, operations):
        return DecoderPremise("+Z")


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
    if "pauliverse" not in backends:
        pytest.skip("install ./verifiers/pauliverse")
    assert backends["pauliverse"].supported_encodings == ("identity", "stabilizer")
    step = lowering().run(logical_one()).save(tmp_path / "rep3.json")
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
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
    source = compile_qasm(f"""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
{gates} measure q[0] -> c[0]; measure q[1] -> c[1];""")
    step = lowering().run(source)
    (gate,) = (rule for rule in step.witness.rules if rule.kind == "gate")
    (result,) = (item for item in _check_step(step).rules if item.rule == gate.id)
    assert (result.status, result.backend) == (expected, "pauliverse")


@pytest.mark.parametrize("lowering", [Rep3BitLowering, XUnderHadamardBasis])
def test_encoded_gate_skips_a_legacy_backend(tmp_path, lowering):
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


def test_same_width_encoding_cannot_claim_a_gate_as_identity(tmp_path):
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
