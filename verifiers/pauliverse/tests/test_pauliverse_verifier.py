from pauliverse_verifier import verify_rule


def gate(name, wire):
    h = 2**-0.5
    matrix = {"x": [[0, 1], [1, 0]], "h": [[h, h], [h, -h]], "z": [[1, 0], [0, -1]]}[name]
    return dict(
        name=f"cliffords.{name}", wires=[wire], parameters=[], matrix=[[(value, 0) for value in row] for row in matrix]
    )


def test_identity_encoding_checks_relative_phase_and_gate_cancellation():
    def check(names):
        rule = dict(
            id="one-wire",
            source=dict(width=1, gates=[gate(name, 0) for name in names]),
            target=dict(width=1, gates=[]),
        )
        return verify_rule(rule)["status"]

    assert check(["h", "h"]) == "VERIFIED"
    assert check(["z"]) == "REFUTED"


def logical_x():
    return dict(
        id="logical-x",
        source=dict(width=1, gates=[gate("x", 0)]),
        target=dict(width=3, gates=[gate("x", i) for i in range(3)]),
        encoding=dict(physical_qubits=3, stabilizers=["+ZZI", "+IZZ"], logical_x="+XXX", logical_z="+ZII"),
    )


def test_invalid_stabilizers_and_non_clifford_gates_decline():
    rule = logical_x()
    rule["encoding"]["stabilizers"][1] = "+ZZI"
    assert verify_rule(rule)["status"] == "UNSUPPORTED"
    rule = logical_x()
    assert verify_rule(rule)["status"] == "VERIFIED"
    h = 2**-0.5
    rule["target"]["gates"][0]["matrix"] = [[(1, 0), (0, 0)], [(0, 0), (h, h)]]
    verdict = verify_rule(rule)
    assert verdict["status"] == "UNSUPPORTED"
    assert verdict["detail"] == "not a Clifford gate"


def test_gates_are_identified_by_matrix_not_name():
    # A gate named x with the matrix of Z acts as Z, so XXX is no longer applied.
    rule = logical_x()
    rule["target"]["gates"][0]["matrix"] = gate("z", 0)["matrix"]
    assert verify_rule(rule)["status"] == "REFUTED"

    identity = dict(
        name="qec.syndrome_extraction", wires=[0], parameters=[], matrix=[[(1, 0), (0, 0)], [(0, 0), (1, 0)]]
    )
    rule = dict(id="identity", source=dict(width=1, gates=[identity]), target=dict(width=1, gates=[]))
    assert verify_rule(rule)["status"] == "VERIFIED"

    renamed = {**gate("h", 0), "name": "other.hadamard"}
    rule = dict(id="h-h", source=dict(width=1, gates=[renamed, gate("h", 0)]), target=dict(width=1, gates=[]))
    assert verify_rule(rule)["status"] == "VERIFIED"


def fixup(case, *, fair_ancilla):
    # An ancilla controls X on the data and is measured; qstack has already
    # replaced the select with the gates of the one case being checked.
    cx = dict(
        name="cliffords.cx",
        wires=[1, 0],
        parameters=[],
        matrix=[[(int(col == pos), 0) for col in range(4)] for pos in (0, 1, 3, 2)],
    )
    prefix = [gate("h", 1)] if fair_ancilla else []
    return dict(
        id="fixup",
        kind="fixup",
        source=dict(width=1, gates=[]),
        helpers=["helper"],
        target=dict(width=2, outputs=[0], operations=[*prefix, cx, {"wire": 1}, *case]),
    )


def test_fixup_checks_one_inlined_case_on_every_noiseless_branch():
    # An ancilla in |0> leaves the data alone, so the identity case holds.
    verdict = verify_rule(fixup([], fair_ancilla=False))
    assert verdict["status"] == "VERIFIED"
    assert verdict["covered_kernels"] == ["helper"]
    assert "obligations" not in verdict and "cases" not in verdict
    # A fair ancilla flips the data on outcome 1, so no single case holds on both branches.
    for case in ([], [gate("x", 0)]):
        verdict = verify_rule(fixup(case, fair_ancilla=True))
        assert verdict["status"] == "REFUTED"
        assert "on measurement outcome" in verdict["detail"]


def test_fixup_declines_a_select():
    select = dict(symbol="test.1:fix", outcomes=[0], wires=[0], cases={})
    verdict = verify_rule(fixup([select], fair_ancilla=False))
    assert verdict["status"] == "UNSUPPORTED"
    assert verdict["detail"] == "instrument operations must be gates or measurements"


def test_fixup_checks_only_the_branch_a_fixed_outcome_keeps():
    def fixed(case, outcome, *, fair_ancilla=True):
        rule = fixup(case, fair_ancilla=fair_ancilla)
        operations = rule["target"]["operations"]
        operations[operations.index({"wire": 1})] = {"wire": 1, "outcome": outcome}
        return verify_rule(rule)["status"]

    # The fair ancilla's random outcome is steered to the fixed value without branching.
    assert fixed([], 0) == "VERIFIED"
    assert fixed([gate("x", 0)], 1) == "VERIFIED"
    assert fixed([], 1) == "REFUTED"
    # An ancilla in |0> never gives 1, so that branch imposes nothing.
    assert fixed([gate("x", 0)], 1, fair_ancilla=False) == "VERIFIED"


def test_fixup_declines_a_preparation():
    rule = fixup([], fair_ancilla=False)
    state = [(2**-0.5, 0.0), (0.5, 0.5)]
    rule["target"]["operations"].insert(0, dict(name="magic.t_state", wires=[1], state=state))
    verdict = verify_rule(rule)
    assert verdict["status"] == "UNSUPPORTED"
    assert "stabilizer formalism" in verdict["detail"]
