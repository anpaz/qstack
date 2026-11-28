from pauliverse_verifier import verify_rule


def gate(name, wire):
    h = 2**-0.5
    matrix = {"x": [[0, 1], [1, 0]], "h": [[h, h], [h, -h]], "z": [[1, 0], [0, -1]]}[name]
    return dict(name=f"cliffords.{name}", wires=[wire], parameters=[],
                matrix=[[(value, 0) for value in row] for row in matrix])


def test_identity_encoding_checks_relative_phase_and_gate_cancellation():
    def check(names):
        rule = dict(id="one-wire", source=dict(width=1, gates=[gate(name, 0) for name in names]),
                    target=dict(width=1, gates=[]))
        return verify_rule(rule)["status"]

    assert check(["h", "h"]) == "VERIFIED"
    assert check(["z"]) == "REFUTED"


def test_invalid_stabilizers_and_unrecognized_gate_semantics_decline():
    rule = dict(id="logical-x", source=dict(width=1, gates=[gate("x", 0)]),
                target=dict(width=3, gates=[gate("x", i) for i in range(3)]),
                encoding=dict(physical_qubits=3, stabilizers=["+ZZI", "+ZZI"], logical_x="+XXX", logical_z="+ZII"))
    assert verify_rule(rule)["status"] == "UNSUPPORTED"
    rule["encoding"]["stabilizers"][1] = "+IZZ"
    rule["target"]["gates"][0]["matrix"] = gate("z", 0)["matrix"]
    assert verify_rule(rule)["status"] == "UNSUPPORTED"


def test_fixup_checks_both_random_outcomes_and_requires_a_working_case_for_each():
    # A fair ancilla controls X on the data. The selector must undo the X
    # exactly when the measured ancilla is one.
    noop = dict(kernel="id", circuit=dict(width=1, gates=[]))
    flip = dict(kernel="flip", circuit=dict(width=1, gates=[gate("x", 0)]))
    select = dict(symbol="test.1:fix", outcomes=[0], wires=[0], cases={"id": noop, "flip": flip})
    cx = dict(
        name="cliffords.cx", wires=[1, 0], parameters=[],
        matrix=[[(int(col == pos), 0) for col in range(4)] for pos in (0, 1, 3, 2)],
    )
    rule = dict(
        id="random-fixup", kind="fixup", source=dict(width=1, gates=[]), helpers=[],
        target=dict(width=2, outputs=[0], operations=[gate("h", 1), cx, {"wire": 1}, select]),
    )
    verdict = verify_rule(rule)
    assert verdict["status"] == "VERIFIED"
    assert verdict["obligations"][0]["outcomes"] == {"0": "id", "1": "flip"}
    select["cases"]["flip"]["circuit"]["gates"] = [gate("z", 0)]
    assert verify_rule(rule)["status"] == "REFUTED"
