from dataclasses import replace

import pytest

from qstack.compilation import CompilationResult, module_text, parse_module
from qstack.dialect.cliffords import CxOp, XOp
from qstack.dialect.core import AllocOp, KernelOp, MeasureOp
from qstack.dialect.qec import SyndromeExtractionOp
from qstack.passes import (
    LoweringPass,
    Replacement,
    inject_syndrome_extraction,
    lower_rep3_bit,
    lower_rep3_phase,
)
from qstack.passes.stabilizer_code import StabilizerChecks
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends, verify
from qstack.verification.model import CaseTag

_ONE = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];"""


def test_mixed_qec_and_clifford_gates_parse_and_execute():
    program = compile_qasm("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/qec.inc";
qubit[1] q; bit[1] c;
x q[0]; syndrome_extraction q[0]; measure q[0] -> c[0];""")
    snapshot = module_text(program)
    assert module_text(parse_module(snapshot)) == snapshot
    for qpu in ("stim", "statevector"):
        assert Machine(num_qubits=1, qpu=qpu).single_shot(program) == [1]


def test_injects_on_both_outputs_of_cx_and_preserves_their_order():
    source = compile_qasm("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
h q[0]; cx q[0], q[1]; measure q[0] -> c[0]; measure q[1] -> c[1];""")
    step = inject_syndrome_extraction(source)
    (kernel,) = (op for op in step.module.body.ops if isinstance(op, KernelOp))
    body = tuple(kernel.body.block.ops)
    for i, op in enumerate(body):
        if isinstance(op, AllocOp):
            assert isinstance(body[i + 1], SyndromeExtractionOp)
            assert body[i + 1].qubit is op.result
        if isinstance(op, MeasureOp):
            assert isinstance(op.qubit.owner, SyndromeExtractionOp)
    index = next(i for i, op in enumerate(body) if isinstance(op, CxOp))
    cx = body[index]
    assert body[index + 1].qubit is cx.control_out
    assert body[index + 2].qubit is cx.target_out
    rules = {rule.id for rule in step.witness.rules if rule.kind == "identity_insertion"}
    insertions = [claim for claim in step.witness.claims if claim.rule in rules]
    assert len(insertions) == 5
    assert all(not claim.source_ops and claim.inputs != claim.outputs for claim in insertions)


def test_insertion_is_verified_by_its_matrix_and_not_its_placement(tmp_path):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")

    class InsertX(LoweringPass):
        pass_id = "test.insert-x"

        def lower_body(self, operations, inputs, context):
            value_map = dict(inputs)
            replacements = []
            for source in operations:
                if isinstance(source, MeasureOp):
                    before = value_map[source.qubit]
                    after = XOp(before)
                    replacements.append(
                        Replacement(
                            (),
                            (after,),
                            ((source.qubit, before),),
                            ((source.qubit, after.result),),
                            kind="identity_insertion",
                        )
                    )
                    value_map[source.qubit] = after.result
                operands = tuple(value_map[value] for value in source.operands)
                target_operations, outputs, kind = self.lower_operation(source, operands, context)
                replacement = self.create_replacement(source, operands, target_operations, outputs, context, kind=kind)
                replacements.append(replacement)
                value_map.update(replacement.outputs)
            return replacements

    source = compile_qasm(_ONE)
    good = inject_syndrome_extraction(source).save(tmp_path / "injection.json")
    assert verify(CompilationResult.load(good.artifact_path)).status == "VERIFIED"
    bad = InsertX().run(source)
    (rule,) = (rule for rule in bad.witness.rules if rule.kind == "identity_insertion")
    (verdict,) = (verdict for verdict in verify(bad).rules if verdict.rule == rule.id)
    assert verdict.status == "REFUTED"


@pytest.mark.parametrize("lowering", [lower_rep3_bit, lower_rep3_phase])
def test_rep3_lowers_explicit_syndrome_operations(lowering):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
    registry = CallbackRegistry()
    step = lowering(inject_syndrome_extraction(compile_qasm(_ONE)), registry)
    assert Machine(num_qubits=5, registry=registry).single_shot(step) == [1]
    assert not any(isinstance(op, SyndromeExtractionOp) for op in step.module.walk())
    pauli = "X" if lowering is lower_rep3_bit else "Z"
    text = module_text(step.module)
    # Tags describe the claim, so they are on its rule and not in the IR.
    assert "qstack.fixes" not in text
    assert module_text(parse_module(text)) == text
    report = verify(step)
    verdicts = {result.rule: result for result in report.rules}
    claims = {rule.id: sum(claim.rule == rule.id for claim in step.witness.claims) for rule in step.witness.rules}

    # With one kind of check, each extraction lowers directly to its round.
    (extraction,) = (rule for rule in step.witness.rules if rule.kind == "fixup")
    assert [op.name for op in extraction.source.operations] == [SyndromeExtractionOp.name]
    assert extraction.case_tags == tuple(CaseTag(str(qubit), fixes=(qubit, pauli)) for qubit in range(3))
    assert not any(rule.kind == "gate" and not rule.target.operations for rule in step.witness.rules)
    assert claims[extraction.id] == 2

    # Every case is checked on its own, each correction after the error it fixes.
    verdict = verdicts[extraction.id]
    assert verdict.status == "VERIFIED"
    assert not verdict.obligations
    assert all(case.status == "VERIFIED" for case in verdict.cases)
    assert {case.label: case.detail for case in verdict.cases} == {
        "none": "keeps the logical action on every noiseless branch",
        **{str(qubit): f"fixes {pauli} on qubit {qubit}" for qubit in range(3)},
    }
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    assert {obligation.kind for item in report.rules for obligation in item.obligations} == {"decoder"}
    assert all(kernel.status == "VERIFIED" for kernel in report.kernels)


@pytest.mark.parametrize(
    ("tags", "refuted"),
    [
        ({"0": (1, "X"), "1": (0, "X")}, {"0", "1"}),
        ({"2": None}, {"2"}),
        ({"2": (2, "Z")}, {"2"}),
    ],
    ids=["swapped", "missing", "wrong-pauli"],
)
def test_a_case_that_does_not_fix_its_tagged_error_is_refuted(tags, refuted, monkeypatch):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")

    claims = StabilizerChecks.claims

    def mistagged(self, source, group, context):
        (claim,) = claims(self, source, group, context)
        fixes = {tag.label: tag.fixes for tag in claim.case_tags}
        for label, tag in tags.items():
            if tag is None:
                del fixes[label]
            else:
                fixes[label] = tag
        return [replace(claim, case_tags=tuple(CaseTag(label, fixes=tag) for label, tag in fixes.items()))]

    monkeypatch.setattr(StabilizerChecks, "claims", mistagged)
    report = verify(lower_rep3_bit(inject_syndrome_extraction(compile_qasm(_ONE)), CallbackRegistry()))
    assert report.status == "REFUTED"
    (verdict,) = (item for item in report.rules if item.cases)
    assert verdict.status == "REFUTED"
    assert {case.label for case in verdict.cases if case.status == "REFUTED"} == refuted
    detail = next(case.detail for case in verdict.cases if case.status == "REFUTED")
    assert detail.startswith("does not keep the logical action" if None in tags.values() else "does not fix")
