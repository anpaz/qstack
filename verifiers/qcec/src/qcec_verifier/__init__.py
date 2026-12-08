"""MQT QCEC verifier for portable, serialized circuit rules."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Mapping


def _qiskit_circuit(circuit: Mapping[str, Any]):
    from qiskit import QuantumCircuit

    qc = QuantumCircuit(int(circuit["width"]))
    for gate in circuit["gates"]:
        name = str(gate["name"])
        method = {
            "cliffords.h": "h",
            "cliffords.x": "x",
            "cliffords.y": "y",
            "cliffords.z": "z",
            "cliffords.s": "s",
            "cliffords.cx": "cx",
            "cliffords.cz": "cz",
            "atoms.rz": "rz",
            "atoms.sx": "sx",
            "qstack.swap": "swap",
            "atoms.cz": "cz",
            "h2.u1": "r",
            "h2.rz": "rz",
            "h2.rzz": "rzz",
            "h2.zz": "rzz",
        }.get(name)
        if method is None:
            raise ValueError(f"MQT QCEC adapter has no mapping for {name}")
        params = dict(gate["parameters"])
        if name == "h2.u1":
            args = (float(params["theta"]), float(params["phi"]))
        elif name == "h2.zz":
            args = (math.pi / 2,)
        elif method in {"rz", "rzz"}:
            args = (float(params["theta"]),)
        else:
            args = ()
        getattr(qc, method)(*args, *(int(wire) for wire in gate["wires"]))
    return qc


# With ancillas, the ZX checker run in parallel with the others reports
# equivalence it does not have (QCEC 3.9.0): an X on a fresh ancilla against
# nothing, and an encoder missing a CX against its own relations.  The alternating
# checker declines ancillas that are not garbage.  An encoder's fresh wires are
# ancillas whose outputs matter, so only the decision-diagram construction and
# simulation checkers run.
_ENCODING_CONFIGURATION = {
    "run_zx_checker": False,
    "run_alternating_checker": False,
    "run_construction_checker": True,
    "run_simulation_checker": True,
}


@dataclass(frozen=True)
class QCECVerifier:
    configuration: dict[str, object] = field(default_factory=dict)
    # QCEC's timeout does not stop its construction checker.  An encoder on 41
    # wires takes seconds a call; one on 85 wires did not finish in minutes.
    max_encoder_qubits: int = 50

    def check(self, rule: Mapping[str, Any]) -> dict[str, Any]:
        """Check one rule; return a JSON-compatible verdict."""
        rule_id = str(rule.get("id", "<unknown>"))
        try:
            backend_version = version("qstack-qcec-verifier")
        except PackageNotFoundError:
            backend_version = None
        common = {
            "rule": rule_id,
            "backend": "qcec",
            "backend_version": backend_version,
            "configuration": self.configuration,
        }
        if rule.get("kind") == "encoder":
            return self.check_encoder(rule, common)
        try:
            source_rule, target_rule = rule["source"], rule["target"]
            if int(source_rule["width"]) != int(target_rule["width"]):
                raise ValueError("unequal circuit widths")
            from mqt import qcec

            source = _qiskit_circuit(source_rule)
            target = _qiskit_circuit(target_rule)
        except (ImportError, KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}
        try:
            result = qcec.verify(source, target, **self.configuration)
        except Exception as exc:
            return {**common, "status": "UNSUPPORTED", "detail": f"QCEC failed: {exc}"}
        criterion = result.equivalence
        raw = getattr(criterion, "name", str(criterion)).lower().rsplit(".", 1)[-1]
        if raw in {"equivalent", "equivalent_up_to_global_phase"}:
            status = "VERIFIED"
        elif raw == "not_equivalent":
            status = "REFUTED"
        else:
            status = "UNSUPPORTED"
        return {**common, "status": status, "detail": str(result), "raw_result": raw}

    def check_encoder(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that the target applies ``E`` to every state of its inputs, by Pauli relations.

        The target's first ``k`` wires are its inputs, and every other wire
        starts in ``|0>``.  With those wires as QCEC ancillas, these calls
        compare the encoder ``C`` with itself, for each input ``b``:

        - ``C; S`` with ``C``, for each stabilizer ``S`` on bundle ``b``;
        - ``Z_b; C; Z_L`` with ``C``, and ``X_b; C; X_L`` with ``C``.

        The first fix ``C|0>`` as logical zero, up to a phase, and the others
        give ``C|1> = X_L C|0>``, so ``C`` applies ``E`` to every state with one
        global phase.  QCEC ignores global phase, which would accept a
        stabilizer with eigenvalue -1, so each Pauli and its sign act
        controlled on one extra wire that is not an ancilla: a wrong sign
        becomes a relative phase between that wire's two values.
        """
        common = {**common, "configuration": {**_ENCODING_CONFIGURATION, "max_qubits": self.max_encoder_qubits}}
        try:
            target, source = rule["target"], rule["source"]
            code = source["encoding"]
            n, inputs = int(code["physical_qubits"]), int(source["inputs"])
            width = int(target["width"])
            outputs = [int(wire) for wire in target["outputs"]]
            if inputs < 1 or width != n * inputs or sorted(outputs) != list(range(width)):
                raise ValueError("an encoder must return each of its wires, one bundle per input")
            if width + 1 > self.max_encoder_qubits:
                raise ValueError(f"encoder width {width} and one control exceed limit {self.max_encoder_qubits}")
            if any("matrix" not in op for op in target["operations"]):
                raise ValueError("an encoder may contain only gates")
            control = width
            encoder = _qiskit_circuit({"width": width + 1, "gates": target["operations"]})
            relations = []
            for block in range(inputs):

                def pauli(word: str) -> tuple[list[tuple[str, int]], int]:
                    if len(word) != n + 1 or word[0] not in "+-" or set(word[1:]) - set("IXYZ"):
                        raise ValueError(f"invalid signed Pauli word {word!r}")
                    letters = [(p, outputs[block * n + i]) for i, p in enumerate(word[1:]) if p != "I"]
                    return letters, 1 if word[0] == "+" else -1

                for word in code["stabilizers"]:
                    relations.append((f"stabilizer {word} on bundle {block}", [], *pauli(word)))
                for name, letter in (("logical_z", "Z"), ("logical_x", "X")):
                    word = code[name]
                    label = f"{letter} on input {block} becomes {name} {word}"
                    relations.append((label, [(letter, block)], *pauli(word)))
            from mqt import qcec
            from mqt.core.plugins.qiskit import qiskit_to_mqt
            from qiskit import QuantumCircuit
        except (ImportError, KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}

        def circuit(before=(), after=(), sign=1):
            qc = QuantumCircuit(width + 1)
            for letter, wire in before:
                getattr(qc, "c" + letter.lower())(control, wire)
            qc.compose(encoder, inplace=True)
            for letter, wire in after:
                getattr(qc, "c" + letter.lower())(control, wire)
            if sign < 0:
                qc.z(control)
            result = qiskit_to_mqt(qc)
            for wire in range(inputs, width):
                result.set_circuit_qubit_ancillary(wire)
            return result

        total = len(relations)
        for index, (label, before, after, sign) in enumerate(relations, 1):
            try:
                result = qcec.verify(circuit(before, after, sign), circuit(), **_ENCODING_CONFIGURATION)
            except Exception as exc:
                return {**common, "status": "UNSUPPORTED", "detail": f"QCEC call {index} of {total} failed: {exc}"}
            raw = result.equivalence.name.lower()
            if raw in {"equivalent", "equivalent_up_to_global_phase"}:
                continue
            where = f"QCEC call {index} of {total}, {label}"
            if raw == "not_equivalent":
                detail = f"{where}: the target does not encode every state"
                return {**common, "status": "REFUTED", "detail": detail, "raw_result": raw}
            return {**common, "status": "UNSUPPORTED", "detail": f"{where}: {raw}", "raw_result": raw}
        return {
            **common,
            "status": "VERIFIED",
            "detail": f"{total} QCEC calls: each stabilizer fixes the encoded states, "
            "and Z and X on each input become logical Z and X",
            "raw_result": "equivalent",
        }


def verify_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    """Entry point consumed by qstack's generic verifier dispatcher."""
    return QCECVerifier().check(rule)


verify_rule.supported_rule_kinds = ("gate", "encoder")


__all__ = ["QCECVerifier", "verify_rule"]
