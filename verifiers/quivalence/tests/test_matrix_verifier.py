"""Contract tests that run without installing qstack."""

from __future__ import annotations

import json
import subprocess
import sys

from quivalence import MatrixVerifier, verify_rule

H = [[(2**-0.5, 0.0), (2**-0.5, 0.0)], [(2**-0.5, 0.0), (-(2**-0.5), 0.0)]]
X = [[(0.0, 0.0), (1.0, 0.0)], [(1.0, 0.0), (0.0, 0.0)]]
NEGATIVE_X = [[(0.0, 0.0), (-1.0, 0.0)], [(-1.0, 0.0), (0.0, 0.0)]]


def _gate(name, matrix):
    return {"name": name, "wires": [0], "parameters": [], "matrix": matrix, "attributes": []}


def _rule(source, target, *, width=1):
    return {
        "id": "rewrite",
        "source": {"width": width, "gates": source},
        "target": {"width": width, "gates": target},
    }


def test_cancellation_and_global_phase() -> None:
    cancellation = verify_rule(_rule([_gate("h", H), _gate("h", H)], []))
    assert cancellation["status"] == "VERIFIED"
    assert cancellation["rule"] == "rewrite"
    assert cancellation["backend"] == "quivalence"
    assert json.loads(json.dumps(cancellation)) == cancellation

    phase = verify_rule(_rule([_gate("x", X)], [_gate("-x", NEGATIVE_X)]))
    assert phase["status"] == "VERIFIED"
    assert phase["configuration"]["equivalence"] == "global_phase"


def test_unsupported_inputs() -> None:
    assert MatrixVerifier(max_qubits=0).check(_rule([], []))["status"] == "UNSUPPORTED"
    malformed = _rule([_gate("bad", [[(float("nan"), 0.0)]])], [])
    assert verify_rule(malformed)["status"] == "UNSUPPORTED"


def test_cli_reports_verdict_and_exit_code(tmp_path) -> None:
    rule_path = tmp_path / "rule.json"
    rule_path.write_text(json.dumps(_rule([_gate("h", H)], [_gate("x", X)])))
    process = subprocess.run(
        [sys.executable, "-m", "quivalence", str(rule_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert process.returncode == 1
    verdict = json.loads(process.stdout)
    assert verdict["status"] == "REFUTED"
    assert verdict["backend"] == "quivalence"


def test_relative_phase_is_not_global_phase() -> None:
    z = [[(1.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (-1.0, 0.0)]]
    assert verify_rule(_rule([], [_gate("z", z)]))["status"] == "REFUTED"


_OMEGA = complex(2**-0.5, 2**-0.5)
T = [[(1.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (_OMEGA.real, _OMEGA.imag)]]
S = [[(1.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (0.0, 1.0)]]
Z = [[(1.0, 0.0), (0.0, 0.0)], [(0.0, 0.0), (-1.0, 0.0)]]
CX = [[(float(column == row), 0.0) for column in (0, 1, 3, 2)] for row in range(4)]


def _injection(outcome, correction=None, *, width=2):
    """T-injection with its select replaced by one case, as qstack sends it."""
    state = [(2**-0.5, 0.0), (0.5, 0.5)]
    operations = [
        {"name": "magic.t_state", "wires": [1], "state": state},
        {"name": "cx", "wires": [0, 1], "parameters": [], "matrix": CX, "attributes": []},
        {"wire": 1, "outcome": outcome},
    ]
    if correction is not None:
        operations.append(_gate("correction", correction))
    return {
        "id": "inject",
        "kind": "fixup",
        "source": {"width": 1, "gates": [_gate("t", T)]},
        "target": {"width": width, "operations": operations, "outputs": [0]},
    }


def test_each_injection_case_gives_t_on_its_own_branch() -> None:
    assert verify_rule.supported_rule_kinds == ("gate", "fixup", "preparation")
    assert verify_rule(_injection(0))["status"] == "VERIFIED"
    assert verify_rule(_injection(1, S))["status"] == "VERIFIED"
    for wrong in (_injection(1), _injection(0, S), _injection(1, Z), _injection(None)):
        verdict = verify_rule(wrong)
        assert verdict["status"] == "REFUTED"
        assert "not a multiple of the source" in verdict["detail"]


def test_a_branch_that_cannot_happen_imposes_nothing() -> None:
    # A bare ancilla in |0> never gives 1, so that branch imposes nothing.
    rule = _injection(1, Z)
    rule["target"]["operations"] = [{"wire": 1, "outcome": 1}]
    verdict = verify_rule(rule)
    assert verdict["status"] == "VERIFIED"
    assert "each of the 0 possible branches" in verdict["detail"]


def test_a_fixup_instrument_must_measure_or_return_every_wire() -> None:
    verdict = verify_rule(_injection(0, width=3))
    assert verdict["status"] == "UNSUPPORTED"
    assert "neither measured nor returned" in verdict["detail"]
    verdict = verify_rule(_injection(0, width=7))
    assert verdict["status"] == "UNSUPPORTED"


_HALF = 2**-0.5
BELL = [(_HALF, 0.0), (0.0, 0.0), (0.0, 0.0), (_HALF, 0.0)]
PLUS_ZERO = [(_HALF, 0.0), (0.0, 0.0), (_HALF, 0.0), (0.0, 0.0)]
H_ON_0 = {"name": "h", "wires": [0], "parameters": [], "matrix": H, "attributes": []}
CX_01 = {"name": "cx", "wires": [0, 1], "parameters": [], "matrix": CX, "attributes": []}


def _preparation(state, operations, *, width=2, outputs=(0, 1)):
    """A preparation replaced by a circuit on fresh wires, as qstack sends it."""
    return {
        "id": "factory",
        "kind": "preparation",
        "source": {"name": "prepared", "wires": list(range(len(outputs))), "state": state},
        "target": {"width": width, "operations": operations, "outputs": list(outputs)},
    }


def test_a_preparation_rule_compares_the_prepared_state() -> None:
    verdict = verify_rule(_preparation(BELL, [H_ON_0, CX_01]))
    assert verdict["status"] == "VERIFIED"
    assert "prepares the source's state" in verdict["detail"]
    # A global phase does not change the state.
    negative = [(-real, -imag) for real, imag in BELL]
    assert verify_rule(_preparation(negative, [H_ON_0, CX_01]))["status"] == "VERIFIED"
    # Without the CX, the target prepares |+0>.
    verdict = verify_rule(_preparation(BELL, [H_ON_0]))
    assert verdict["status"] == "REFUTED"
    assert "does not prepare the source's state" in verdict["detail"]
    # The outputs give the order of the source's wires.
    assert verify_rule(_preparation(PLUS_ZERO, [H_ON_0]))["status"] == "VERIFIED"
    assert verify_rule(_preparation(PLUS_ZERO, [H_ON_0], outputs=(1, 0)))["status"] == "REFUTED"


def test_a_preparation_rule_checks_a_state_not_a_matrix() -> None:
    # Seven wires are past the matrix limit, but one state of seven wires is not.
    zero = [(1.0, 0.0)] + [(0.0, 0.0)] * 127
    verdict = verify_rule(_preparation(zero, [], width=7, outputs=tuple(range(7))))
    assert verdict["status"] == "VERIFIED"
    assert verdict["configuration"]["max_state_qubits"] == 10
    assert MatrixVerifier(max_state_qubits=1).check(_preparation(BELL, [H_ON_0, CX_01]))["status"] == "UNSUPPORTED"
    verdict = verify_rule(_preparation(BELL[:2], [H_ON_0, CX_01]))
    assert verdict["status"] == "UNSUPPORTED"
    assert "does not match the target's outputs" in verdict["detail"]
