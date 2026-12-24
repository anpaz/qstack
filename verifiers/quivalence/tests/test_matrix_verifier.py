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


def _case(label, claims, gates=()):
    return {"label": label, "kernel": f"case_{label}", "circuit": {"width": 1, "gates": list(gates)}, "claims": claims}


def _injection(cases=None, *, width=2):
    """T-injection as qstack sends it: the magic state as its definition, H then T, and its select.

    ``cases`` are the select's cases; by default case ``"0"`` does nothing on
    bit 0 being 0, and case ``"1"`` applies S on bit 0 being 1.
    """
    if cases is None:
        cases = [_case("0", [[[0, 0]]]), _case("1", [[[0, 1]]], [_gate("s", S)])]
    operations = [
        {"name": "cliffords.h", "wires": [1], "parameters": [], "matrix": H, "attributes": []},
        {"name": "magic.t", "wires": [1], "parameters": [], "matrix": T, "attributes": []},
        {"name": "cx", "wires": [0, 1], "parameters": [], "matrix": CX, "attributes": []},
        {"wire": 1},
        {"symbol": "t.1:correction", "outcomes": [0], "wires": [0], "cases": cases},
    ]
    return {
        "id": "inject",
        "kind": "fixup",
        "source": {"width": 1, "gates": [_gate("t", T)]},
        "target": {"width": width, "operations": operations, "outputs": [0]},
    }


def test_each_injection_case_gives_t_on_its_own_branch() -> None:
    assert verify_rule.supported_rule_kinds == ("gate", "fixup", "preparation", "encoder")
    verdict = verify_rule(_injection())
    assert verdict["status"] == "VERIFIED"
    assert "each of the 2 possible branches" in verdict["detail"]
    wrong = (
        [_case("0", [[[0, 1]]]), _case("1", [[[0, 0]]], [_gate("s", S)])],  # swapped tags
        [_case("0", [[[0, 0]]]), _case("1", [[[0, 1]]], [_gate("z", Z)])],  # wrong correction
        [_case("0", [[[0, 0]], [[0, 1]]])],  # one case for both values
    )
    for cases in wrong:
        verdict = verify_rule(_injection(cases))
        assert verdict["status"] == "REFUTED"
        assert "not a multiple of the source" in verdict["detail"]


def test_a_reachable_value_no_case_is_tagged_for_is_declined() -> None:
    for cases in ([_case("0", [[[0, 0]]])], [_case("0", [[[0, 0]]]), _case("1", [], [_gate("s", S)])]):
        verdict = verify_rule(_injection(cases))
        assert verdict["status"] == "UNSUPPORTED"
        assert verdict["detail"] == "no case of @t.1:correction is tagged for its bits 1"


def test_a_branch_that_cannot_happen_needs_no_case() -> None:
    # A bare ancilla in |0> never gives 1, so that value needs no case.
    rule = _injection([_case("0", [[[0, 0]]])])
    rule["source"]["gates"] = []
    rule["target"]["operations"][:3] = []
    verdict = verify_rule(rule)
    assert verdict["status"] == "VERIFIED"
    assert "each of the 1 possible branches" in verdict["detail"]


def test_a_fixup_instrument_must_measure_or_return_every_wire() -> None:
    verdict = verify_rule(_injection(width=3))
    assert verdict["status"] == "UNSUPPORTED"
    assert "neither measured nor returned" in verdict["detail"]
    verdict = verify_rule(_injection(width=7))
    assert verdict["status"] == "UNSUPPORTED"


H_ON_0 = {"name": "h", "wires": [0], "parameters": [], "matrix": H, "attributes": []}
CX_01 = {"name": "cx", "wires": [0, 1], "parameters": [], "matrix": CX, "attributes": []}
X_ON_0, Z_ON_0 = (
    {"name": n, "wires": [0], "parameters": [], "matrix": m, "attributes": []} for n, m in (("x", X), ("z", Z))
)


def _preparation(source, operations, *, width=2, outputs=(0, 1), source_width=None):
    """A preparation replaced by a circuit on fresh wires, as qstack sends it.

    The source is the preparation's definition: gates on fresh wires.
    """
    source_width = len(outputs) if source_width is None else source_width
    return {
        "id": "prepare",
        "kind": "preparation",
        "source": {"width": source_width, "operations": source, "outputs": list(range(source_width))},
        "target": {"width": width, "operations": operations, "outputs": list(outputs)},
    }


def test_a_preparation_rule_compares_the_prepared_state() -> None:
    bell = [H_ON_0, CX_01]
    verdict = verify_rule(_preparation(bell, [H_ON_0, CX_01]))
    assert verdict["status"] == "VERIFIED"
    assert "prepares the source's state" in verdict["detail"]
    # A global phase does not change the state: X Z X = -Z takes |0> to -|0>.
    assert verify_rule(_preparation([], [X_ON_0, Z_ON_0, X_ON_0]))["status"] == "VERIFIED"
    # Without the CX, the target prepares |+0>.
    verdict = verify_rule(_preparation(bell, [H_ON_0]))
    assert verdict["status"] == "REFUTED"
    assert "does not prepare the source's state" in verdict["detail"]
    # The outputs give the order of the source's wires.
    assert verify_rule(_preparation([H_ON_0], [H_ON_0]))["status"] == "VERIFIED"
    assert verify_rule(_preparation([H_ON_0], [H_ON_0], outputs=(1, 0)))["status"] == "REFUTED"


def test_a_preparation_rule_checks_a_state_not_a_matrix() -> None:
    # Seven wires are past the matrix limit, but one state of seven wires is not.
    verdict = verify_rule(_preparation([], [], width=7, outputs=tuple(range(7))))
    assert verdict["status"] == "VERIFIED"
    assert verdict["configuration"]["max_state_qubits"] == 10
    assert MatrixVerifier(max_state_qubits=1).check(_preparation([H_ON_0, CX_01], [H_ON_0, CX_01]))["status"] == (
        "UNSUPPORTED"
    )
    verdict = verify_rule(_preparation([H_ON_0], [H_ON_0, CX_01], source_width=1))
    assert verdict["status"] == "UNSUPPORTED"
    assert "does not match the target's outputs" in verdict["detail"]


_CX = [
    [(1, 0), (0, 0), (0, 0), (0, 0)],
    [(0, 0), (1, 0), (0, 0), (0, 0)],
    [(0, 0), (0, 0), (0, 0), (1, 0)],
    [(0, 0), (0, 0), (1, 0), (0, 0)],
]
_Z = [[(1, 0), (0, 0)], [(0, 0), (-1, 0)]]


def _on(name, matrix, *wires):
    return {"name": name, "wires": list(wires), "parameters": [], "matrix": matrix, "attributes": []}


def _encoder(gates, logical_x="+XXX", inputs=1, outputs=None):
    """The bit-flip repetition code, one bundle per input: |0> -> |000>, |1> -> |111>."""
    code = {"physical_qubits": 3, "stabilizers": ["+ZZI", "+IZZ"], "logical_x": logical_x, "logical_z": "+ZZZ"}
    return {
        "id": "encode",
        "kind": "encoder",
        "source": {"name": "__qstack_encode_1", "inputs": inputs, "encoding": code},
        "target": {"width": 3 * inputs, "operations": gates, "outputs": outputs or list(range(3 * inputs))},
    }


_REPETITION = [_on("cx", _CX, 0, 1), _on("cx", _CX, 0, 2)]


def test_an_encoder_rule_compares_the_encoder_on_every_state() -> None:
    verdict = verify_rule(_encoder(_REPETITION))
    assert verdict["status"] == "VERIFIED", verdict["detail"]
    verdict = verify_rule(_encoder(_REPETITION[:1]))
    assert verdict["status"] == "REFUTED"
    assert "does not encode every state" in verdict["detail"]
    # A relative phase between |0_L> and |1_L> is not a global phase.
    assert verify_rule(_encoder([_on("z", _Z, 0), *_REPETITION]))["status"] == "REFUTED"
    assert verify_rule(_encoder([_on("z", _Z, 0), *_REPETITION], logical_x="-XXX"))["status"] == "VERIFIED"


def test_each_input_of_an_encoder_rule_has_its_own_bundle() -> None:
    gates = [_on("cx", _CX, 0, 2), _on("cx", _CX, 0, 3), _on("cx", _CX, 1, 4), _on("cx", _CX, 1, 5)]
    assert verify_rule(_encoder(gates, inputs=2, outputs=[0, 2, 3, 1, 4, 5]))["status"] == "VERIFIED"
    assert verify_rule(_encoder(gates, inputs=2, outputs=[1, 4, 5, 0, 2, 3]))["status"] == "REFUTED"
    verdict = MatrixVerifier(max_state_qubits=5).check(_encoder(gates, inputs=2, outputs=[0, 2, 3, 1, 4, 5]))
    assert verdict["status"] == "UNSUPPORTED"
    assert "exceeds state limit 5" in verdict["detail"]
