from dataclasses import replace

import pytest

from qstack.compilation import CompilationResult
from qstack.dialect.core import AllocOp, CallOp, DecoderOp, KernelOp, SelectOp, SelectorOp
from qstack.passes import inject_syndrome_extraction
from qstack.passes.steane import lower_steane, steane_decode_bits
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module
from qstack.verification import VerificationReport, installed_rule_backends, verify

_PROGRAM = '''QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];
'''


def test_steane_generates_named_syndrome_kernels_and_executes() -> None:
    registry = CallbackRegistry()
    output = lower_steane(inject_syndrome_extraction(lower(parse(_PROGRAM))), registry)
    validate_module(output)
    assert any(isinstance(op, KernelOp) and "syndrome" in op.sym_name.data for op in output.body.ops)
    assert any(isinstance(op, CallOp) for op in output.walk())
    assert any(isinstance(op, SelectOp) for op in output.walk())
    syndrome_kernels = [
        op
        for op in output.body.ops
        if isinstance(op, KernelOp) and "syndrome" in op.sym_name.data
    ]
    assert {sum(isinstance(inner, AllocOp) for inner in op.body.block.ops) for op in syndrome_kernels} == {3}
    assert Machine(num_qubits=10, registry=registry).single_shot(output) == [1]


def test_steane_witness_records_fixups_and_introduced_kernels(tmp_path) -> None:
    source = inject_syndrome_extraction(lower(parse(_PROGRAM)))
    result = lower_steane(source, CallbackRegistry()).save(tmp_path / "steane.json")
    loaded = CompilationResult.load(result.artifact_path)
    assert loaded.witness == result.witness
    witness = loaded.witness
    assert witness is not None
    assert len(witness.introduced_kernels) == 17
    assert {claim.kernel for claim in witness.claims} == {"main"}

    correction, = (rule for rule in witness.rules if rule.source.operations[0].name == "qec.syndrome_extraction")
    assert correction.kind == "fixup"
    assert any(op.name == "qstack.select" for op in correction.target.operations)

    report = verify(loaded, backends=())
    assert report.status == "UNSUPPORTED"
    verdicts = {rule.rule: rule.status for rule in report.rules}
    assert verdicts[correction.id] == "UNSUPPORTED"
    assert {entry.kernel: entry.status for entry in report.kernels} == {
        "main": "VERIFIED",
        **dict.fromkeys(witness.introduced_kernels, "UNSUPPORTED"),
    }

    incomplete = replace(witness, introduced_kernels=witness.introduced_kernels[:-1])
    forged = CompilationResult.from_step(source, loaded.module, incomplete)
    report = verify(forged, backends=())
    assert report.status == "REFUTED"
    assert "introduced kernels do not match the target" in report.detail


@pytest.mark.parametrize("gate", ["x q[0];", "h q[0];", "z q[0];", "cx q[0],q[1];"])
def test_steane_verifies_noiseless_fixup_and_reports_unreachable_cases(tmp_path, gate):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
    source = lower(parse(f'''QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
{gate} measure q[0] -> c[0]; measure q[1] -> c[1];'''))
    step = lower_steane(inject_syndrome_extraction(source), CallbackRegistry())
    report = verify(step)
    assert report.status == "UNSUPPORTED"
    assert report.detail == "unreached correction cases need error tags"
    verdicts = {item.rule: item for item in report.rules}
    by_op = {rule.source.operations[0].name: verdicts[rule.id] for rule in step.witness.rules}
    for source_op, verdict in by_op.items():
        assert verdict.status == ("UNSUPPORTED" if source_op == "qec.syndrome_extraction" else "VERIFIED")
    assert by_op[f"cliffords.{gate.split()[0]}"].backend == "pauliverse"

    fixup = by_op["qec.syndrome_extraction"]
    assert fixup.backend == "pauliverse"
    assert "all reachable noiseless branches implement the logical operation" in fixup.detail
    selector, = fixup.obligations
    assert selector.outcomes == {"000": "none"}
    assert selector.symbol == "steane.2:syndrome"
    assert selector.implementation == "steane:syndrome"
    assert sum(case.status == "UNSUPPORTED" for case in fixup.cases) == 14
    assert all((case.label == "none") == (case.status == "VERIFIED") for case in fixup.cases)
    assert {kernel.kernel for kernel in report.kernels if kernel.status == "VERIFIED"} == {
        "main", "__qstack_steane_2_identity", "__qstack_steane_2_bit_syndrome", "__qstack_steane_2_phase_syndrome",
    }
    measurement, = (verdicts[rule.id] for rule in step.witness.rules if rule.kind == "measurement")
    decoder, = measurement.obligations
    assert len(decoder.outcomes) == 16
    assert all(bits.count("1") % 2 == bit for bits, bit in decoder.outcomes.items())
    report.save(tmp_path / "report.json")
    assert VerificationReport.load(tmp_path / "report.json") == report


def test_steane_decoder_corrects_one_bit_fault() -> None:
    assert steane_decode_bits((1, 0, 0, 0, 0, 0, 0)) == 0


def test_repeated_steane_uses_fresh_callback_sources() -> None:
    registry = CallbackRegistry()
    first = lower_steane(inject_syndrome_extraction(lower(parse(_PROGRAM))), registry)
    output = lower_steane(inject_syndrome_extraction(first), registry)
    validate_module(output)
    assert [op.sym_name.data for op in output.body.ops if isinstance(op, DecoderOp)] == [
        "steane.2:decode",
        "steane.4:decode",
    ]
    assert [op.sym_name.data for op in output.body.ops if isinstance(op, SelectorOp)] == [
        "steane.2:syndrome",
        "steane.4:syndrome",
    ]
    assert Machine(num_qubits=100, registry=registry).single_shot(output) == [1]
