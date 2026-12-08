from dataclasses import replace
from itertools import product

import pytest

from qstack.compilation import CompilationResult
from qstack.dialect.core import AllocOp, CallOp, DecoderOp, KernelOp, SelectOp, SelectorOp
from qstack.passes import inject_syndrome_extraction
from qstack.passes.steane import SteaneLowering, lower_steane, steane_decode_bits
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module
from qstack.verification import VerificationReport, installed_rule_backends
from qstack.verification.model import CaseTag
from qstack.verification.verifier import _check_step

_PROGRAM = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];
"""


def test_steane_generates_one_kernel_per_check_and_executes() -> None:
    registry = CallbackRegistry()
    output = lower_steane(inject_syndrome_extraction(lower(parse(_PROGRAM))), registry)
    validate_module(output)
    names = [op.sym_name.data for op in output.body.ops if isinstance(op, KernelOp)]
    checks = [op for op in output.body.ops if isinstance(op, KernelOp) and "_check_" in op.sym_name.data]
    assert len(checks) == 6 and sum("_fix_" in name for name in names) == 6
    # Each check kernel measures one check with one ancilla.
    assert {sum(isinstance(inner, AllocOp) for inner in op.body.block.ops) for op in checks} == {1}
    assert any(isinstance(op, CallOp) for op in output.walk())
    selects = [op for op in output.walk() if isinstance(op, SelectOp)]
    assert selects and all(set(op.cases.data) == {"done", "fixup"} and len(op.bit_operands) == 1 for op in selects)
    assert Machine(num_qubits=8, registry=registry).single_shot(output) == [1]


def test_steane_witness_records_fixups_and_introduced_kernels(tmp_path) -> None:
    source = inject_syndrome_extraction(lower(parse(_PROGRAM)))
    result = lower_steane(source, CallbackRegistry()).save(tmp_path / "steane.json")
    loaded = CompilationResult.load(result.artifact_path)
    assert loaded.witness == result.witness
    witness = loaded.witness
    assert witness is not None
    assert len(witness.introduced_kernels) == 13
    assert {claim.kernel for claim in witness.claims} == {"main"}

    # The extraction becomes the identity, followed by one insertion per check.
    (identity,) = (
        rule for rule in witness.rules if [op.name for op in rule.source.operations] == ["qec.syndrome_extraction"]
    )
    assert identity.kind == "gate" and not identity.target.operations
    corrections = [rule for rule in witness.rules if rule.kind == "fixup"]
    assert len(corrections) == 6
    assert all(not rule.source.operations for rule in corrections)
    assert all(sum(op.name == "qstack.select" for op in rule.target.operations) == 1 for rule in corrections)
    assert all(
        rule.case_tags == (CaseTag(0, "done", ((0, 0),)), CaseTag(0, "fixup", ((0, 1),))) for rule in corrections
    )

    report = _check_step(loaded, backends=())
    assert report.status == "UNSUPPORTED"
    verdicts = {rule.rule: rule.status for rule in report.rules}
    assert all(verdicts[rule.id] == "UNSUPPORTED" for rule in corrections)
    assert {entry.kernel: entry.status for entry in report.kernels} == {
        "main": "VERIFIED",
        **dict.fromkeys(witness.introduced_kernels, "UNSUPPORTED"),
    }

    incomplete = replace(witness, introduced_kernels=witness.introduced_kernels[:-1])
    forged = CompilationResult.from_step(source, loaded.module, incomplete)
    report = _check_step(forged, backends=())
    assert report.status == "REFUTED"
    assert "introduced kernels do not match the target" in report.detail


@pytest.mark.parametrize("gate", ["x q[0];", "h q[0];", "z q[0];", "s q[0];", "cx q[0],q[1];"])
def test_steane_verifies_every_check_round(tmp_path, gate):
    if not any(backend.name == "pauliverse" for backend in installed_rule_backends()):
        pytest.skip("install ./verifiers/pauliverse")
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


def test_the_steane_decoder_meets_its_premise() -> None:
    # On every word with even parity under the Z checks, the decoder returns the parity of all seven bits.
    for bits in product((0, 1), repeat=7):
        if all(sum(bits[i] for i in support) % 2 == 0 for support in ((0, 1, 3, 4), (0, 2, 3, 5), (1, 2, 3, 6))):
            assert steane_decode_bits(bits) == sum(bits) % 2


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
    report = _check_step(lower_steane(source, CallbackRegistry()))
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
        "steane.2:fix_check",
        "steane.4:fix_check",
    ]
    assert Machine(num_qubits=100, registry=registry).single_shot(output) == [1]
