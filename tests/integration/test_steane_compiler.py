from dataclasses import replace

import pytest

from qstack.compilation import CompilationResult
from qstack.dialect.core import AllocOp, CallOp, DecoderOp, KernelOp, SelectOp, SelectorOp
from qstack.passes import inject_syndrome_extraction
from qstack.passes.steane import SteaneLowering, lower_steane, steane_decode_bits
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module
from qstack.verification import VerificationReport, installed_rule_backends, verify

_PROGRAM = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];
"""


def test_steane_generates_named_syndrome_kernels_and_executes() -> None:
    registry = CallbackRegistry()
    output = lower_steane(inject_syndrome_extraction(lower(parse(_PROGRAM))), registry)
    validate_module(output)
    assert any(isinstance(op, KernelOp) and "syndrome" in op.sym_name.data for op in output.body.ops)
    assert any(isinstance(op, CallOp) for op in output.walk())
    assert any(isinstance(op, SelectOp) for op in output.walk())
    syndrome_kernels = [op for op in output.body.ops if isinstance(op, KernelOp) and "syndrome" in op.sym_name.data]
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

    # The extraction becomes the identity, followed by one insertion per kind of check.
    (identity,) = (
        rule for rule in witness.rules if [op.name for op in rule.source.operations] == ["qec.syndrome_extraction"]
    )
    assert identity.kind == "gate" and not identity.target.operations
    corrections = [rule for rule in witness.rules if rule.kind == "fixup"]
    assert len(corrections) == 2
    assert all(not rule.source.operations for rule in corrections)
    assert all(sum(op.name == "qstack.select" for op in rule.target.operations) == 1 for rule in corrections)

    report = verify(loaded, backends=())
    assert report.status == "UNSUPPORTED"
    verdicts = {rule.rule: rule.status for rule in report.rules}
    assert all(verdicts[rule.id] == "UNSUPPORTED" for rule in corrections)
    assert {entry.kernel: entry.status for entry in report.kernels} == {
        "main": "VERIFIED",
        **dict.fromkeys(witness.introduced_kernels, "UNSUPPORTED"),
    }

    incomplete = replace(witness, introduced_kernels=witness.introduced_kernels[:-1])
    forged = CompilationResult.from_step(source, loaded.module, incomplete)
    report = verify(forged, backends=())
    assert report.status == "REFUTED"
    assert "introduced kernels do not match the target" in report.detail


@pytest.mark.parametrize("gate", ["x q[0];", "h q[0];", "z q[0];", "s q[0];", "cx q[0],q[1];"])
def test_steane_verifies_every_correction_case(tmp_path, gate):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
    source = lower(parse(f"""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] c;
{gate} measure q[0] -> c[0]; measure q[1] -> c[1];"""))
    step = lower_steane(inject_syndrome_extraction(source), CallbackRegistry())
    report = verify(step)
    assert report.status == "VERIFIED_MODULO_CLASSICAL_OBLIGATIONS"
    verdicts = {item.rule: item for item in report.rules}
    assert all(verdicts[rule.id].status == "VERIFIED" for rule in step.witness.rules)
    by_op = {
        rule.source.operations[0].name: verdicts[rule.id] for rule in step.witness.rules if rule.source.operations
    }
    assert by_op[f"cliffords.{gate.split()[0]}"].backend == "pauliverse"
    assert by_op["qec.syndrome_extraction"].backend == "pauliverse"

    # Each kind of check has its own claim, and every case of its select is checked on its own.
    fixed = {}
    for rule in step.witness.rules:
        if rule.kind != "fixup":
            continue
        fixup = verdicts[rule.id]
        assert fixup.backend == "pauliverse"
        assert not fixup.obligations
        assert len(fixup.cases) == 8
        assert all(case.status == "VERIFIED" for case in fixup.cases)
        (selector,) = {case.selector for case in fixup.cases}
        fixed[selector] = {case.detail for case in fixup.cases if case.label != "none"}
    assert fixed == {
        "steane.2:bit_syndrome": {f"fixes X on qubit {qubit}" for qubit in range(7)},
        "steane.2:phase_syndrome": {f"fixes Z on qubit {qubit}" for qubit in range(7)},
    }
    assert all(kernel.status == "VERIFIED" for kernel in report.kernels)
    (measurement,) = (verdicts[rule.id] for rule in step.witness.rules if rule.kind == "measurement")
    (decoder,) = measurement.obligations
    assert len(decoder.outcomes) == 16
    assert all(bits.count("1") % 2 == bit for bits, bit in decoder.outcomes.items())
    report.save(tmp_path / "report.json")
    assert VerificationReport.load(tmp_path / "report.json") == report


def test_steane_s_is_logical_s() -> None:
    # S S = Z and H Z H = X, so the program always measures 1.
    source = lower(parse("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; h q[0]; s q[0]; s q[0]; h q[0]; measure q[0] -> c[0];"""))
    registry = CallbackRegistry()
    step = lower_steane(source, registry)
    assert {tuple(Machine(num_qubits=7, registry=registry).single_shot(step)) for _ in range(10)} == {(1,)}


def test_steane_refutes_s_on_each_qubit_alone(monkeypatch) -> None:
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
    # S on every qubit is S-dagger on the code.
    monkeypatch.setattr(SteaneLowering, "_lower_s", SteaneLowering._lower_one_qubit)
    source = lower(parse("""QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; s q[0]; measure q[0] -> c[0];"""))
    report = verify(lower_steane(source, CallbackRegistry()))
    assert report.status == "REFUTED"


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
        "steane.2:bit_syndrome",
        "steane.2:phase_syndrome",
        "steane.4:bit_syndrome",
        "steane.4:phase_syndrome",
    ]
    assert Machine(num_qubits=100, registry=registry).single_shot(output) == [1]
