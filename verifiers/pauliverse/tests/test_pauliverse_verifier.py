import pytest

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
    # An ancilla controls X on the data and is measured; ``case`` follows the measurement.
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


def select(*cases):
    """A one-bit select on the measurement, each case ``(label, claimed values, gates)``, acting on the data."""
    return dict(
        symbol="test.1:fix",
        outcomes=[0],
        wires=[0],
        cases=[
            dict(
                label=label,
                kernel=f"case_{label}",
                circuit=dict(width=1, gates=list(gates)),
                claims=[[[0, value]] for value in values],
            )
            for label, values, gates in cases
        ],
    )


def test_a_fixup_without_a_select_holds_on_every_noiseless_branch():
    # An ancilla in |0> leaves the data alone.
    verdict = verify_rule(fixup([], fair_ancilla=False))
    assert verdict["status"] == "VERIFIED"
    assert "obligations" not in verdict and "cases" not in verdict
    # A fair ancilla flips the data on outcome 1, so nothing after it can hold on both branches.
    for case in ([], [gate("x", 0)]):
        verdict = verify_rule(fixup(case, fair_ancilla=True))
        assert verdict["status"] == "REFUTED"
        assert verdict["detail"].startswith("encoded Bell stabilizer")


def test_a_select_of_paulis_is_checked_on_every_branch_at_once():
    right = select(("0", [0], []), ("1", [1], [gate("x", 0)]))
    assert verify_rule(fixup([right], fair_ancilla=True))["status"] == "VERIFIED"
    swapped = select(("0", [1], []), ("1", [0], [gate("x", 0)]))
    verdict = verify_rule(fixup([swapped], fair_ancilla=True))
    assert verdict["status"] == "REFUTED"
    # One outcome-complete run covers both branches, so there is no single outcome to name.
    assert "on measurement outcome" not in verdict["detail"]


def test_a_select_with_a_non_pauli_case_is_checked_branch_by_branch():
    h = gate("h", 0)
    verdict = verify_rule(fixup([select(("0", [0], []), ("1", [1], [h, gate("z", 0), h]))], fair_ancilla=True))
    assert verdict["status"] == "VERIFIED"
    verdict = verify_rule(fixup([select(("0", [0], []), ("1", [1], [h]))], fair_ancilla=True))
    assert verdict["status"] == "REFUTED"
    assert "on measurement outcome 1" in verdict["detail"]


def test_a_reachable_value_no_case_is_tagged_for_is_declined():
    for cases in ((("0", [0], []),), (("0", [0], []), ("1", [], [gate("x", 0)]))):
        verdict = verify_rule(fixup([select(*cases)], fair_ancilla=True))
        assert verdict["status"] == "UNSUPPORTED"
        assert verdict["detail"] == "no case of @test.1:fix is tagged for its bits 1"
    # An ancilla in |0> never gives 1, so that value needs no case.
    assert verify_rule(fixup([select(("0", [0], []))], fair_ancilla=False))["status"] == "VERIFIED"


_REP3 = dict(physical_qubits=3, stabilizers=["+ZZI", "+IZZ"], logical_x="+XXX", logical_z="+ZII")
_PHASE = dict(physical_qubits=3, stabilizers=["+XXI", "+IXX"], logical_x="+ZZZ", logical_z="+XII")


def measurement(code, premise, gates=()):
    return dict(
        id="measure",
        kind="measurement",
        encoding=code,
        target=dict(width=3, outputs=[], operations=[*gates, *({"wire": w} for w in (0, 1, 2))]),
        decoder=dict(symbol="test.1:decode", outcomes=[0, 1, 2], premise=premise),
    )


@pytest.mark.parametrize(
    ("code", "gates", "logical_z", "stabilizers", "status"),
    [
        (_REP3, (), "+ZII", ["+ZZI", "+IZZ"], "VERIFIED"),
        (_REP3, (), "+IIZ", ["+ZIZ"], "VERIFIED"),  # logical Z times a stabilizer is logical Z
        (_REP3, (), "-ZII", [], "REFUTED"),
        (_REP3, (), "+ZII", ["+ZII"], "REFUTED"),  # not a stabilizer
        (_REP3, (gate("x", 0),), "+ZII", [], "REFUTED"),  # the gate flips the bit the premise reads
        (_PHASE, tuple(gate("h", w) for w in range(3)), "+ZII", ["+ZZI", "+IZZ"], "VERIFIED"),
        (_PHASE, (), "+ZII", [], "REFUTED"),  # without the H gates the bits do not read logical Z
    ],
)
def test_a_measurement_confirms_the_parity_its_decoder_premise_states(code, gates, logical_z, stabilizers, status):
    verdict = verify_rule(measurement(code, dict(logical_z=logical_z, stabilizers=stabilizers), gates))
    assert verdict["status"] == status
    assert "obligations" not in verdict


def test_a_measurement_without_a_premise_is_declined():
    verdict = verify_rule(measurement(_REP3, None))
    assert verdict["status"] == "UNSUPPORTED"
    assert verdict["detail"] == "the measurement states no premise for its decoder"


def test_fixup_declines_a_magic_state():
    """A magic state arrives as its definition, H then T on a fresh wire; T is not Clifford."""
    rule = fixup([], fair_ancilla=False)
    rule["target"]["operations"][:0] = [gate("h", 1), T(1)]
    verdict = verify_rule(rule)
    assert verdict["status"] == "UNSUPPORTED"
    assert "not a Clifford gate" in verdict["detail"]


_CX = [
    [(1, 0), (0, 0), (0, 0), (0, 0)],
    [(0, 0), (1, 0), (0, 0), (0, 0)],
    [(0, 0), (0, 0), (0, 0), (1, 0)],
    [(0, 0), (0, 0), (1, 0), (0, 0)],
]


def cx(control, target):
    return dict(name="cliffords.cx", wires=[control, target], parameters=[], matrix=_CX)


def encoder_rule(operations, logical_x="+XXX", inputs=1, outputs=None):
    """The bit-flip repetition code, one bundle per input: |0> -> |000>, |1> -> |111>."""
    code = dict(physical_qubits=3, stabilizers=["+ZZI", "+IZZ"], logical_x=logical_x, logical_z="+ZZZ")
    return dict(
        id="encode",
        kind="encoder",
        source=dict(name="__qstack_encode_1", inputs=inputs, encoding=code),
        target=dict(width=3 * inputs, operations=operations, outputs=outputs or list(range(3 * inputs))),
    )


REPETITION = [cx(0, 1), cx(0, 2)]


@pytest.mark.parametrize(
    "operations, logical_x, status",
    [
        (REPETITION, "+XXX", "VERIFIED"),
        (REPETITION[:1], "+XXX", "REFUTED"),
        # A sign that only a relative phase shows: Z on the input makes E|1> = -|111>.
        ([gate("z", 0), *REPETITION], "+XXX", "REFUTED"),
        ([gate("z", 0), *REPETITION], "-XXX", "VERIFIED"),
        (REPETITION, "-XXX", "REFUTED"),
        ([*REPETITION, gate("x", 2)], "+XXX", "REFUTED"),
    ],
)
def test_an_encoder_takes_each_bell_pair_to_the_encoded_bell_state(operations, logical_x, status):
    verdict = verify_rule(encoder_rule(operations, logical_x))
    assert verdict["status"] == status, verdict["detail"]
    if status == "REFUTED":
        assert verdict["detail"].startswith("the target does not encode every state")


def test_each_input_of_an_encoder_has_its_own_bundle():
    operations = [cx(0, 2), cx(0, 3), cx(1, 4), cx(1, 5)]
    assert verify_rule(encoder_rule(operations, inputs=2, outputs=[0, 2, 3, 1, 4, 5]))["status"] == "VERIFIED"
    assert verify_rule(encoder_rule(operations, inputs=2, outputs=[1, 4, 5, 0, 2, 3]))["status"] == "REFUTED"
    measured = encoder_rule([*REPETITION, dict(wire=2)])
    assert verify_rule(measured)["status"] == "UNSUPPORTED"


def T(wire):
    return dict(name="magic.t", wires=[wire], parameters=[], matrix=[[(1, 0), (0, 0)], [(0, 0), (2**-0.5, 2**-0.5)]])


def preparation(source, target, *, width=1, target_width=None, code=None):
    """A preparation rule: the target, from |0...0>, must give the source's state in the code."""
    n = 1 if code is None else code["physical_qubits"]
    rule = dict(
        id="prepare",
        kind="preparation",
        source=dict(width=width, operations=source, outputs=list(range(width))),
        target=dict(
            width=target_width or n * width, operations=target, outputs=list(range(target_width or n * width))
        ),
    )
    if code is not None:
        rule["encoding"] = code
    return rule


REP3 = dict(physical_qubits=3, stabilizers=["+ZZI", "+IZZ"], logical_x="+XXX", logical_z="+ZZZ")


@pytest.mark.parametrize(
    "source, target, status",
    [
        ([], [], "VERIFIED"),
        ([gate("h", 0)], [gate("h", 0)], "VERIFIED"),
        ([gate("h", 0)], [], "REFUTED"),
        ([gate("x", 0)], [gate("x", 0)], "VERIFIED"),
        # |-> two ways: H X |0> and Z H |0>.
        ([gate("x", 0), gate("h", 0)], [gate("h", 0), gate("z", 0)], "VERIFIED"),
        ([gate("x", 0), gate("h", 0)], [gate("h", 0)], "REFUTED"),
    ],
)
def test_a_preparation_gives_the_state_its_source_prepares(source, target, status):
    assert verify_rule(preparation(source, target))["status"] == status


@pytest.mark.parametrize(
    "source, target, status",
    [
        ([], [], "VERIFIED"),
        ([], [gate("x", 0), gate("x", 1), gate("x", 2)], "REFUTED"),
        ([gate("h", 0)], [gate("h", 0), cx(0, 1), cx(0, 2)], "VERIFIED"),
        ([gate("x", 0), gate("h", 0)], [gate("h", 0), gate("z", 0), cx(0, 1), cx(0, 2)], "VERIFIED"),
        ([gate("x", 0), gate("h", 0)], [gate("h", 0), cx(0, 1), cx(0, 2)], "REFUTED"),
        ([gate("h", 0)], [gate("h", 0), cx(0, 1)], "REFUTED"),
    ],
)
def test_a_preparation_gives_the_state_in_the_code(source, target, status):
    verdict = verify_rule(preparation(source, target, code=REP3))
    assert verdict["status"] == status, verdict["detail"]


def test_an_entangled_preparation_is_encoded_bundle_by_bundle():
    bell = [gate("h", 0), cx(0, 1)]
    encoded = [gate("h", 0), cx(0, 1), cx(0, 2), cx(0, 3), cx(3, 4), cx(3, 5)]
    assert verify_rule(preparation(bell, encoded, width=2, code=REP3))["status"] == "VERIFIED"
    assert verify_rule(preparation(bell, encoded[:-1], width=2, code=REP3))["status"] == "REFUTED"


def test_a_non_clifford_preparation_declines():
    verdict = verify_rule(preparation([gate("h", 0), T(0)], [gate("h", 0), T(0)]))
    assert verdict["status"] == "UNSUPPORTED"
