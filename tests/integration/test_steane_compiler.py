import re
import shutil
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
from qstack.verification import VerificationError, generate_docket, installed_rule_backends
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

    # The extraction becomes one fixup claim, its round: one select per check.
    corrections = [rule for rule in witness.rules if rule.kind == "fixup"]
    (round_,) = corrections
    assert [op.name for op in round_.source.operations] == ["qec.syndrome_extraction"]
    assert sum(op.name == "qstack.select" for op in round_.target.operations) == 6
    assert round_.case_tags == tuple(
        tag for index in range(6) for tag in (CaseTag(index, "done", ((0, 0),)), CaseTag(index, "fixup", ((0, 1),)))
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


@pytest.mark.skipif(shutil.which("dot") is None, reason="HTML graph export uses Graphviz")
def test_the_docket_draws_introduced_kernels(tmp_path) -> None:
    result = lower_steane(inject_syndrome_extraction(lower(parse(_PROGRAM))), CallbackRegistry())
    output = tmp_path / "docket.html"
    generate_docket(result, output, witness_only=True)
    html = output.read_text()
    names = result.witness.introduced_kernels
    assert html.count("<svg ") == len(result.witness.kernels) + 2 * len(result.witness.rules) + len(names)

    navigation = html.split("</nav>", 1)[0]
    links = {name: f"introduced-{i}" for i, name in enumerate(names)}
    (round_,) = (i for i, rule in enumerate(result.witness.rules) if rule.kind == "fixup")
    panels = {
        match[1]: match[0]
        for match in re.finditer(
            r'<section class="panel" id="([^"]+)".*?(?=<section class="panel"|</main>)', html, re.DOTALL
        )
    }
    for name, link in links.items():
        assert f'<a href="#{link}"><span>@{name}</span>' in navigation
        assert "<svg " in panels[link]
        # The round's rule calls or selects every kernel it introduces.
        assert f'<a href="#rule-{round_}">' in panels[link]

    # Calls link to their kernel, and each select lists the kernel of every case.
    fixup = panels[f"rule-{round_}"]
    for name, link in links.items():
        if "_check_" in name:
            assert f'xlink:href="#{link}"' in fixup
        else:
            label = "done" if name.endswith("_identity") else "fixup"
            assert f'<code>{label}</code> → <a href="#{link}"><code>@{name}</code></a>' in fixup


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
    with pytest.raises(VerificationError) as error:
        lower_steane(source, CallbackRegistry())
    assert error.value.report.status == "REFUTED"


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
