"""What qstack's tests share with the tests each verifier runs through qstack's passes.

Programs, passes made wrong on purpose, helpers that read a step's verdicts, and
``UnitaryBackend``, a small rule backend that lets the core's tests run without
an installed verifier.
"""

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from qstack.dialect.core import SelectOp
from qstack.encoding import Encoding
from qstack.passes import (
    InlineCalls,
    Rep3BitLowering,
    Rep3PhaseLowering,
    inject_syndrome_extraction,
    lower_rep3_bit,
    lower_steane,
    lower_surface_code,
    lower_t_injection,
    lower_toy_to_clifford_t,
    optimize_cliffords,
)
from qstack.passes import stabilizer_code
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends
from qstack.verification.model import CircuitRule, DecoderPremise
from qstack.verification.plugins import RuleResult
from qstack.verification.verifier import _check_step

# H T^4 H = H Z H = X, so the program always measures 1.
FOUR_T = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; t q[0]; t q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""

ONE = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c; x q[0]; measure q[0] -> c[0];"""


def require_backends(*names):
    """Skip the test unless every named rule backend is installed."""
    missing = sorted(set(names) - {backend.name for backend in installed_rule_backends()})
    if missing:
        pytest.skip("install " + " and ".join(f"./verifiers/{name}" for name in missing))


def _unitary(circuit):
    """The matrix of a rule's circuit; wire zero, and a gate's first wire, are the most significant bits."""
    width = circuit.width
    matrix = np.eye(1 << width, dtype=complex).reshape((2,) * width + (1 << width,))
    for gate in circuit.gates:
        arity = len(gate.wires)
        local = np.array([[complex(*entry) for entry in row] for row in gate.matrix]).reshape((2,) * (2 * arity))
        matrix = np.tensordot(local, matrix, axes=(list(range(arity, 2 * arity)), list(gate.wires)))
        matrix = np.moveaxis(matrix, list(range(arity)), list(gate.wires))
    return matrix.reshape(1 << width, 1 << width)


class UnitaryBackend:
    """A rule backend for qstack's own tests: it compares the matrices of a gate rule's two circuits.

    It decides gate rules under the identity encoding on a few qubits, up to one
    global phase, and declines every other rule.
    """

    name = "unitary"

    def check(self, rule):
        if not isinstance(rule, CircuitRule) or not rule.encoding.is_identity:
            return RuleResult(rule.id, self.name, "UNSUPPORTED", "only gate rules under the identity encoding")
        if rule.source.width != rule.target.width or rule.source.width > 6:
            return RuleResult(rule.id, self.name, "UNSUPPORTED", "the circuits are too wide or of unequal width")
        source, target = _unitary(rule.source), _unitary(rule.target)
        overlap = np.vdot(target, source)
        phase = overlap / abs(overlap) if abs(overlap) > 1e-12 else 1.0
        error = float(np.max(np.abs(source - phase * target)))
        status = "VERIFIED" if error < 1e-9 else "REFUTED"
        return RuleResult(rule.id, self.name, status, f"largest matrix difference up to global phase {error:.3g}")


def fixup(step):
    """The one fixup rule of a step."""
    (rule,) = (rule for rule in step.witness.rules if rule.kind == "fixup")
    return rule


def verdict_of(report, result, kind):
    """The report's verdict on the one rule of ``kind`` in the step."""
    (rule,) = (rule for rule in result.witness.rules if rule.kind == kind)
    (verdict,) = (item for item in report.rules if item.rule == rule.id)
    return verdict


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


def steane_step(registry):
    """Four T gates, injected and then encoded in the Steane code."""
    return lower_steane(lower_t_injection(compile_qasm(FOUR_T), registry), registry)


def tag_rounds_with(monkeypatch, tags):
    """Make rep3's check rounds tag every select with ``tags``, which name select 0."""

    def check_tags(operations, selector):
        selects = sum(isinstance(op, SelectOp) for op in operations)
        return tuple(replace(tag, select=index) for index in range(selects) for tag in tags)

    monkeypatch.setattr(stabilizer_code, "check_tags", check_tags)


def lower_rounds():
    return lower_rep3_bit(inject_syndrome_extraction(compile_qasm(ONE)), CallbackRegistry())


def round_verdicts(step):
    report = _check_step(step, cache=False)
    rounds = {rule.id for rule in step.witness.rules if rule.kind == "fixup"}
    return report, [item for item in report.rules if item.rule in rounds]


def prepare_one_example():
    """The prepare_one example notebook's program, with its rotation inlined and optimized."""
    notebook = Path(__file__).parents[1] / "examples/prepare_one.ipynb"
    cells = ("".join(cell["source"]) for cell in json.loads(notebook.read_text())["cells"])
    source = next(cell.split("\n", 1)[1] for cell in cells if cell.startswith("%%qasm prep_one"))
    step = lower_toy_to_clifford_t(compile_qasm(source))
    return optimize_cliffords(InlineCalls({"rotate"}).run(step))


def t_state_step(distance, rounds=True):
    """The prepare_one example in the surface code, whose magic state the code pass encodes with its encoder kernel."""
    registry = CallbackRegistry()
    registry.selector("repeat_until_one")(lambda bits: "0" if bits[0] else "1")
    injected = lower_t_injection(prepare_one_example(), registry)
    scheduled = inject_syndrome_extraction(injected) if rounds else injected
    return lower_surface_code(scheduled, registry, distance=distance)


def encoder_verdict(step, backends=None):
    """The step's status, and the status and backend of its one encoder rule."""
    report = _check_step(step, backends=backends, cache=False)
    verdict = verdict_of(report, step, "encoder")
    return report.status, verdict.status, verdict.backend
