"""Standalone dense-matrix checker for portable circuit-rule dictionaries.

It checks gate rules; fixups whose cases qstack has already inlined, which
are circuits of gates, preparations and measurements, each branch on its own;
and preparation rules, whose target must prepare a given state.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any, Mapping

import numpy as np


def _version() -> str | None:
    try:
        return version("quivalence")
    except PackageNotFoundError:
        return None


def _embedded(gate: Mapping[str, Any], width: int) -> np.ndarray:
    name = str(gate["name"])
    wires = tuple(int(wire) for wire in gate["wires"])
    if len(set(wires)) != len(wires) or any(wire < 0 or wire >= width for wire in wires):
        raise ValueError(f"{name}: invalid circuit wire")
    local = np.asarray(
        [[complex(float(real), float(imag)) for real, imag in row] for row in gate["matrix"]],
        dtype=complex,
    )
    local_dim = 1 << len(wires)
    if local.shape != (local_dim, local_dim):
        raise ValueError(f"{name}: expected a {local_dim}×{local_dim} matrix")
    if not np.isfinite(local).all():
        raise ValueError(f"{name}: matrix contains non-finite entries")
    dim = 1 << width
    result = np.zeros((dim, dim), dtype=complex)
    for column in range(dim):
        bits = [(column >> (width - 1 - index)) & 1 for index in range(width)]
        local_column = 0
        for wire in wires:
            local_column = (local_column << 1) | bits[wire]
        for local_row in range(local_dim):
            row_bits = bits.copy()
            for position, wire in enumerate(wires):
                row_bits[wire] = (local_row >> (len(wires) - 1 - position)) & 1
            row = 0
            for bit in row_bits:
                row = (row << 1) | bit
            result[row, column] += local[local_row, local_column]
    return result


def circuit_matrix(circuit: Mapping[str, Any], *, max_qubits: int = 6) -> np.ndarray:
    """Compose a circuit from its serialized gate matrices and wire indices."""
    width = int(circuit["width"])
    if width < 0 or width > max_qubits:
        raise ValueError(f"circuit width {width} exceeds matrix limit {max_qubits}")
    result = np.eye(1 << width, dtype=complex)
    for gate in circuit["gates"]:
        result = _embedded(gate, width) @ result
    return result


_MAX_BRANCH_BITS = 12


def _complex_rows(rows: Any) -> np.ndarray:
    return np.asarray([[complex(float(real), float(imag)) for real, imag in row] for row in rows], dtype=complex)


def _fixup_branches(rule: Mapping[str, Any], *, max_qubits: int) -> list[tuple[str, np.ndarray]]:
    """Return each measurement branch of a fixup instrument and the map it applies."""
    inputs = int(rule["source"]["width"])
    if len(rule["target"]["outputs"]) != inputs:
        raise ValueError("a fixup instrument must return one wire per source wire")
    return _instrument_branches(rule["target"], inputs, max_qubits=max_qubits)


def _instrument_branches(target: Mapping[str, Any], inputs: int, *, max_qubits: int) -> list[tuple[str, np.ndarray]]:
    """Return each measurement branch of an instrument and the map it applies.

    The instrument's first ``inputs`` wires are its inputs; every other wire
    is allocated in ``|0>``, and a preparation then gives it its state.  A
    measurement keeps the branch for each value, or only its fixed
    ``outcome``.  On each branch, the map takes the input wires to the
    instrument's outputs; every other wire must have been measured.
    """
    width = int(target["width"])
    outputs = tuple(int(wire) for wire in target["outputs"])
    if width > max_qubits or inputs > width:
        raise ValueError(f"instrument width {width} exceeds matrix limit {max_qubits}")
    if len(set(outputs)) != len(outputs) or any(wire < 0 or wire >= width for wire in outputs):
        raise ValueError("an instrument must return distinct wires")
    dim = 1 << width
    start = np.zeros((dim, 1 << inputs), dtype=complex)
    for column in range(1 << inputs):
        start[column << (width - inputs), column] = 1.0
    branches: list[tuple[tuple[int, ...], dict[int, int], np.ndarray]] = [((), {}, start)]
    free = 0
    for op in target["operations"]:
        if "matrix" in op:
            branches = [(bits, measured, _embedded(op, width) @ state) for bits, measured, state in branches]
        elif "state" in op:
            wires = tuple(int(wire) for wire in op["wires"])
            column = np.asarray([complex(float(real), float(imag)) for real, imag in op["state"]], dtype=complex)
            if column.shape != (1 << len(wires),):
                raise ValueError(f"{op['name']}: state does not match its wires")
            # The wires are fresh, so |state><0| prepares them.
            local = np.zeros((len(column), len(column)), dtype=complex)
            local[:, 0] = column
            prepare = _embedded({"name": op["name"], "wires": wires, "matrix": _local_rows(local)}, width)
            branches = [(bits, measured, prepare @ state) for bits, measured, state in branches]
        elif "wire" in op:
            wire = int(op["wire"])
            fixed = op.get("outcome")
            values = (0, 1) if fixed is None else (int(fixed),)
            if fixed is None:
                free += 1
                if free > _MAX_BRANCH_BITS:
                    raise ValueError(f"more than {_MAX_BRANCH_BITS} unfixed measurements")
            following = []
            for bits, measured, state in branches:
                if wire in measured or wire in outputs:
                    raise ValueError(f"wire {wire} is measured twice or measured and returned")
                for value in values:
                    projector = np.zeros((2, 2), dtype=complex)
                    projector[value, value] = 1.0
                    project = _embedded({"name": "measure", "wires": (wire,), "matrix": _local_rows(projector)}, width)
                    following.append(((*bits, value), {**measured, wire: value}, project @ state))
            branches = following
        else:
            raise ValueError("fixup instrument operations must be gates, preparations or measurements")
    result = []
    for bits, measured, state in branches:
        if set(measured) | set(outputs) != set(range(width)):
            raise ValueError("an instrument leaves a wire neither measured nor returned")
        rows = []
        for output in range(1 << len(outputs)):
            index = 0
            for wire in range(width):
                if wire in measured:
                    bit = measured[wire]
                else:
                    bit = (output >> (len(outputs) - 1 - outputs.index(wire))) & 1
                index = (index << 1) | bit
            rows.append(index)
        result.append(("".join(map(str, bits)), state[rows, :]))
    return result


def _local_rows(matrix: np.ndarray) -> list[list[tuple[float, float]]]:
    """Serialize a matrix the way gates carry theirs."""
    return [[(float(value.real), float(value.imag)) for value in row] for row in matrix]


@dataclass(frozen=True)
class MatrixVerifier:
    max_qubits: int = 6
    max_state_qubits: int = 10
    atol: float = 1e-10

    def check_preparation(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that the target, run on fresh wires, prepares the source's state on its outputs.

        The source is a state, not a circuit.  The target starts with every
        wire in ``|0>``; on every possible branch, its outputs must hold a
        nonzero multiple of the source's state.  It is one state rather than
        a matrix, so it has its own qubit limit.
        """
        try:
            expected = np.asarray(
                [complex(float(real), float(imag)) for real, imag in rule["source"]["state"]], dtype=complex
            )
            if expected.shape != (1 << len(rule["target"]["outputs"]),):
                raise ValueError("the source's state does not match the target's outputs")
            branches = _instrument_branches(rule["target"], 0, max_qubits=self.max_state_qubits)
        except (KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}
        possible = 0
        for bits, prepared in branches:
            prepared = prepared[:, 0]
            if np.abs(prepared).max(initial=0.0) <= self.atol:
                continue
            possible += 1
            factor = np.vdot(expected, prepared) / np.vdot(expected, expected)
            error = float(np.abs(prepared - factor * expected).max())
            where = f"on measurement outcome {bits}" if bits else "with no measurements"
            if abs(factor) <= self.atol or error > self.atol:
                return {
                    **common,
                    "status": "REFUTED",
                    "detail": f"{where}, the target does not prepare the source's state (error {error:.6g})",
                }
        return {
            **common,
            "status": "VERIFIED",
            "detail": f"each of the {possible} possible branches prepares the source's state up to a nonzero factor",
        }

    def check_fixup(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that every possible branch of a select-free fixup applies the source.

        A branch whose map is zero cannot happen and imposes nothing.  On every
        other branch the map must be a nonzero multiple of the source's
        matrix; the multiple's size is the branch's amplitude, and its phase
        is a global phase of that branch alone.
        """
        try:
            source = circuit_matrix(rule["source"], max_qubits=self.max_qubits)
            branches = _fixup_branches(rule, max_qubits=self.max_qubits)
        except (KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}
        possible = 0
        for bits, applied in branches:
            if np.abs(applied).max(initial=0.0) <= self.atol:
                continue
            possible += 1
            factor = np.vdot(source, applied) / np.vdot(source, source)
            error = float(np.abs(applied - factor * source).max())
            where = f"on measurement outcome {bits}" if bits else "with no measurements"
            if abs(factor) <= self.atol or error > self.atol:
                return {
                    **common,
                    "status": "REFUTED",
                    "detail": f"{where}, the target is not a multiple of the source (error {error:.6g})",
                }
        return {
            **common,
            "status": "VERIFIED",
            "detail": f"each of the {possible} possible branches applies the source up to a nonzero factor",
        }

    def check(self, rule: Mapping[str, Any]) -> dict[str, Any]:
        """Return a JSON-serializable rule verdict; no qstack imports are used."""
        rule_id = str(rule.get("id", "<unknown>"))
        configuration = {
            "max_qubits": self.max_qubits,
            "max_state_qubits": self.max_state_qubits,
            "atol": self.atol,
            "equivalence": "global_phase",
        }
        common = {
            "rule": rule_id,
            "backend": "quivalence",
            "backend_version": _version(),
            "configuration": configuration,
        }
        if rule.get("kind") == "fixup":
            return self.check_fixup(rule, common)
        if rule.get("kind") == "preparation":
            return self.check_preparation(rule, common)
        try:
            source_circuit = rule["source"]
            target_circuit = rule["target"]
            if int(source_circuit["width"]) != int(target_circuit["width"]):
                raise ValueError("unequal circuit widths")
            source = circuit_matrix(source_circuit, max_qubits=self.max_qubits)
            target = circuit_matrix(target_circuit, max_qubits=self.max_qubits)
        except (KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}
        # Instruments are unchanged by one input-independent global phase.
        # Align the whole matrix once; aligning columns separately would hide
        # relative phases and accept semantically different circuits.
        overlap = np.vdot(target, source)
        phase = overlap / abs(overlap) if abs(overlap) else 1.0
        difference = np.abs(source - phase * target)
        worst = tuple(int(index) for index in np.unravel_index(np.argmax(difference), difference.shape))
        error = float(difference[worst])
        if error > self.atol:
            return {
                **common,
                "status": "REFUTED",
                "detail": (
                    f"matrix entry {worst} differs by {error:.6g}: "
                    f"source={source[worst]!r}, target={target[worst]!r}"
                ),
            }
        return {**common, "status": "VERIFIED", "detail": f"maximum matrix error up to global phase {error:.6g}"}


def verify_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    """Entry-point function used by qstack and standalone callers."""
    return MatrixVerifier().check(rule)


verify_rule.supported_rule_kinds = ("gate", "fixup", "preparation")


__all__ = ["MatrixVerifier", "circuit_matrix", "verify_rule"]
