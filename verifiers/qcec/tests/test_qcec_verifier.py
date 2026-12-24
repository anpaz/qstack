"""Tests for the standalone QCEC plugin's serialized-rule contract."""

from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from qcec_verifier import QCECVerifier, verify_rule
from qcec_verifier import _qiskit_circuit


def _rule():
    h = {"name": "cliffords.h", "wires": [0], "parameters": []}
    return {
        "id": "cancel",
        "source": {"width": 1, "gates": [h, h]},
        "target": {"width": 1, "gates": []},
    }


@pytest.mark.parametrize(
    "criterion, status",
    [
        ("equivalent", "VERIFIED"),
        ("equivalent_up_to_global_phase", "VERIFIED"),
        ("equivalent_up_to_phase", "UNSUPPORTED"),
        ("not_equivalent", "REFUTED"),
    ],
)
def test_qcec_checks_only_serialized_rule(monkeypatch, criterion, status) -> None:
    calls = []

    class QuantumCircuit:
        def __init__(self, width):
            self.width = width
            self.gates = []

        def h(self, wire):
            self.gates.append(("h", wire))

    def compare(source, target, **configuration):
        calls.append((source, target, configuration))
        return SimpleNamespace(equivalence=SimpleNamespace(name=criterion))

    qiskit = ModuleType("qiskit")
    qiskit.QuantumCircuit = QuantumCircuit
    mqt = ModuleType("mqt")
    mqt.qcec = SimpleNamespace(verify=compare)
    monkeypatch.setitem(sys.modules, "qiskit", qiskit)
    monkeypatch.setitem(sys.modules, "mqt", mqt)

    verdict = QCECVerifier({"timeout": 3}).check(_rule())
    assert verdict["status"] == status
    assert verdict["raw_result"] == criterion
    assert calls[0][0].gates == [("h", 0), ("h", 0)]
    assert calls[0][1].gates == []
    assert calls[0][2] == {"timeout": 3}
    json.dumps(verdict)


def test_unsupported_rule_does_not_need_qcec() -> None:
    rule = _rule()
    rule["target"] = {"width": 2, "gates": []}
    assert verify_rule(rule)["status"] == "UNSUPPORTED"


def test_qiskit_gate_mapping_when_installed() -> None:
    pytest.importorskip("qiskit")
    circuit = _qiskit_circuit(
        {
            "width": 2,
            "gates": [
                {"name": "cliffords.h", "wires": [0], "parameters": []},
                {"name": "h2.zz", "wires": [0, 1], "parameters": []},
            ],
        }
    )
    assert [instruction.operation.name for instruction in circuit.data] == ["h", "rzz"]


def test_qcec_real_integration_when_installed() -> None:
    pytest.importorskip("qiskit")
    pytest.importorskip("mqt.qcec")
    assert verify_rule(_rule())["status"] == "VERIFIED"


_CX = [
    [[1, 0], [0, 0], [0, 0], [0, 0]],
    [[0, 0], [1, 0], [0, 0], [0, 0]],
    [[0, 0], [0, 0], [0, 0], [1, 0]],
    [[0, 0], [0, 0], [1, 0], [0, 0]],
]
_ONE = {"z": [[[1, 0], [0, 0]], [[0, 0], [-1, 0]]], "x": [[[0, 0], [1, 0]], [[1, 0], [0, 0]]]}


def _gate(name, *wires):
    matrix = _CX if name == "cx" else _ONE[name]
    return {"name": f"cliffords.{name}", "wires": list(wires), "parameters": [], "matrix": matrix}


def _encoder_rule(gates, logical_x="+XXX", inputs=1, outputs=None):
    """The bit-flip repetition code: |0> -> |000>, |1> -> |111>, one bundle per input."""
    width = 3 * inputs
    return {
        "id": "encode",
        "kind": "encoder",
        "source": {
            "name": "__qstack_encode_1",
            "inputs": inputs,
            "encoding": {
                "physical_qubits": 3,
                "stabilizers": ["+ZZI", "+IZZ"],
                "logical_x": logical_x,
                "logical_z": "+ZZZ",
            },
        },
        "target": {"width": width, "operations": gates, "outputs": outputs or list(range(width))},
    }


_REPETITION = [_gate("cx", 0, 1), _gate("cx", 0, 2)]


@pytest.mark.parametrize(
    "gates, logical_x, status, failing",
    [
        (_REPETITION, "+XXX", "VERIFIED", None),
        # QCEC's ZX checker, run in parallel as by default, accepts this encoder (QCEC 3.9.0).
        (_REPETITION[:1], "+XXX", "REFUTED", "stabilizer +IZZ"),
        # A sign that only a relative phase shows: Z on the input makes E|1> = -|111>.
        ([_gate("z", 0), *_REPETITION], "+XXX", "REFUTED", "X on input 0 becomes logical_x +XXX"),
        ([_gate("z", 0), *_REPETITION], "-XXX", "VERIFIED", None),
        (_REPETITION, "-XXX", "REFUTED", "X on input 0 becomes logical_x -XXX"),
        # An X on a fresh wire breaks a stabilizer.
        ([*_REPETITION, _gate("x", 2)], "+XXX", "REFUTED", "stabilizer +IZZ"),
    ],
)
def test_an_encoder_is_checked_by_signed_pauli_relations(gates, logical_x, status, failing) -> None:
    pytest.importorskip("mqt.qcec")
    verdict = verify_rule(_encoder_rule(gates, logical_x))
    assert verdict["status"] == status, verdict["detail"]
    if failing:
        assert failing in verdict["detail"] and "does not encode every state" in verdict["detail"]
    else:
        assert verdict["detail"].startswith("4 QCEC calls")
    assert verdict["configuration"]["run_zx_checker"] is False
    json.dumps(verdict)


def test_each_input_has_its_own_bundle() -> None:
    pytest.importorskip("mqt.qcec")
    gates = [_gate("cx", 0, 2), _gate("cx", 0, 3), _gate("cx", 1, 4), _gate("cx", 1, 5)]
    assert verify_rule(_encoder_rule(gates, inputs=2, outputs=[0, 2, 3, 1, 4, 5]))["status"] == "VERIFIED"
    swapped = verify_rule(_encoder_rule(gates, inputs=2, outputs=[1, 4, 5, 0, 2, 3]))
    assert swapped["status"] == "REFUTED"
    assert "Z on input 0 becomes logical_z" in swapped["detail"]


def test_an_encoder_wider_than_the_limit_is_unsupported() -> None:
    verdict = QCECVerifier(max_encoder_qubits=3).check(_encoder_rule(_REPETITION))
    assert verdict["status"] == "UNSUPPORTED"
    assert "exceed limit 3" in verdict["detail"]
