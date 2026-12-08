"""Standalone dense-matrix checker for portable circuit-rule dictionaries.

It checks gate rules; fixups, circuits of gates, measurements and selects,
each branch on its own; preparation rules, whose target must prepare the
state its source circuit prepares; and encoder rules, whose target must apply
a stabilizer code's encoder to every state.  In every circuit, wires past the
inputs start in ``|0>``.  On each branch, a select applies the case tagged
for the value of its bits; a possible branch that no case is tagged for is
declined.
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


def _gate_data(gate: Mapping[str, Any], width: int) -> tuple[tuple[int, ...], np.ndarray]:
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
    return wires, local


def _embedded(gate: Mapping[str, Any], width: int) -> np.ndarray:
    wires, local = _gate_data(gate, width)
    local_dim = len(local)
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


def _code_basis(encoding: Mapping[str, Any]) -> np.ndarray:
    """The code's logical zero and logical one as the columns of a ``2^n x 2`` matrix.

    Logical zero is fixed by every stabilizer and logical Z, up to a phase,
    and logical one is logical X applied to it.
    """
    n = int(encoding["physical_qubits"])
    if n < 1:
        raise ValueError("a code has at least one physical qubit")
    indices = np.arange(1 << n)

    def pauli_action(word):
        if len(word) != n + 1 or word[0] not in "+-" or set(word[1:]) - set("IXYZ"):
            raise ValueError(f"invalid signed Pauli word {word!r}")
        flip = int("".join("1" if p in "XY" else "0" for p in word[1:]), 2)
        sign = int("".join("1" if p in "YZ" else "0" for p in word[1:]), 2)
        inputs = indices ^ flip
        parity = np.bitwise_count(inputs & sign).astype(int) % 2
        phase = (1 if word[0] == "+" else -1) * 1j ** word.count("Y")
        return inputs, phase * (1 - 2 * parity)

    # Project onto the joint +1 eigenspace of the checks and logical Z.
    # A basis column can vanish for signed codes. Any nonzero column gives |0_L>.
    checks = [pauli_action(w) for w in (*encoding["stabilizers"], encoding["logical_z"])]
    for column in indices:
        zero = np.zeros(len(indices), dtype=complex)
        zero[column] = 1
        for inputs, phase in checks:
            zero = (zero + phase * zero[inputs]) / 2
            if not zero.any():
                break
        if zero.any():
            zero /= np.linalg.norm(zero)
            break
    else:
        raise ValueError("the signed stabilizers have no logical zero state")
    inputs, phase = pauli_action(encoding["logical_x"])
    return np.column_stack((zero, phase * zero[inputs]))


def _apply_local(state, width, wires, local):
    """Apply a local gate to every input column."""
    axes = tuple(range(len(wires)))
    tensor = np.moveaxis(state.reshape((2,) * width + (-1,)), wires, axes)
    columns = tensor.reshape(1 << len(wires), -1)
    result = local @ columns
    return np.moveaxis(result.reshape(tensor.shape), axes, wires).reshape(state.shape)


def _fixup_branches(rule: Mapping[str, Any], *, max_qubits: int) -> list[tuple[str, np.ndarray]]:
    """Return each measurement branch of a fixup instrument and the map it applies."""
    inputs = int(rule["source"]["width"])
    if len(rule["target"]["outputs"]) != inputs:
        raise ValueError("a fixup instrument must return one wire per source wire")
    return _instrument_branches(rule["target"], inputs, max_qubits=max_qubits)


def _claimed_case(select: Mapping[str, Any], bits: tuple[int, ...]) -> Mapping[str, Any] | None:
    """The case of a select tagged for the value its bits have on a branch, if one is."""
    values = tuple(bits[int(index)] for index in select["outcomes"])
    for case in select["cases"]:
        for claim in case["claims"]:
            if all(values[int(bit)] == int(value) for bit, value in claim):
                return case
    return None


def _instrument_branches(target: Mapping[str, Any], inputs: int, *, max_qubits: int) -> list[tuple[str, np.ndarray]]:
    """Return each measurement branch of an instrument and the map it applies.

    The instrument's first ``inputs`` wires are its inputs; every other wire
    is allocated in ``|0>``.  A measurement keeps the branch for each value.
    A select applies, on each branch, the case tagged for the value of its
    bits; a branch no case is tagged for must be impossible.  On each branch,
    the map takes the input wires to the instrument's outputs; every other
    wire must have been measured.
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
    measurements = 0
    for op in target["operations"]:
        if "matrix" in op:
            wires, local = _gate_data(op, width)
            branches = [
                (bits, measured, _apply_local(state, width, wires, local)) for bits, measured, state in branches
            ]
        elif "wire" in op:
            wire = int(op["wire"])
            measurements += 1
            if measurements > _MAX_BRANCH_BITS:
                raise ValueError(f"more than {_MAX_BRANCH_BITS} measurements")
            following = []
            for bits, measured, state in branches:
                if wire in measured or wire in outputs:
                    raise ValueError(f"wire {wire} is measured twice or measured and returned")
                for value in (0, 1):
                    projector = np.zeros((2, 2), dtype=complex)
                    projector[value, value] = 1.0
                    projected = _apply_local(state, width, (wire,), projector)
                    following.append(((*bits, value), {**measured, wire: value}, projected))
            branches = following
        elif "cases" in op:
            wires = tuple(int(wire) for wire in op["wires"])
            following = []
            for bits, measured, state in branches:
                if np.abs(state).max(initial=0.0) <= 1e-12:
                    # An impossible branch needs no case.
                    following.append((bits, measured, state))
                    continue
                case = _claimed_case(op, bits)
                if case is None:
                    value = "".join(str(bits[int(index)]) for index in op["outcomes"])
                    raise ValueError(f"no case of @{op['symbol']} is tagged for its bits {value}")
                for gate in case["circuit"]["gates"]:
                    local_wires, local = _gate_data(gate, len(wires))
                    state = _apply_local(state, width, tuple(wires[wire] for wire in local_wires), local)
                following.append((bits, measured, state))
            branches = following
        else:
            raise ValueError("instrument operations must be gates, measurements or selects")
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


@dataclass(frozen=True)
class MatrixVerifier:
    max_qubits: int = 6
    max_state_qubits: int = 10
    atol: float = 1e-10

    def check_preparation(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that the target, run on fresh wires, prepares the state its source prepares.

        The source is a circuit of gates on fresh wires, the definition of
        what it prepares.  The target starts with every wire in ``|0>``; on
        every possible branch, its outputs must hold a nonzero multiple of the
        source's state.  Each is one state rather than a matrix, so they have
        their own qubit limit.
        """
        try:
            target, source = rule["target"], rule["source"]
            width = max(int(target["width"]), int(source["width"]))
            if width > self.max_state_qubits:
                raise ValueError(f"preparation width {width} exceeds state limit {self.max_state_qubits}")
            if len(source["outputs"]) != len(target["outputs"]):
                raise ValueError("the source's state does not match the target's outputs")
            source_branches = _instrument_branches(source, 0, max_qubits=self.max_state_qubits)
            if len(source_branches) != 1:
                raise ValueError("a preparation's source measures nothing")
            expected = source_branches[0][1][:, 0]
            branches = _instrument_branches(target, 0, max_qubits=self.max_state_qubits)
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

    def check_encoder(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that the target applies the code's encoder ``E`` to every state of its inputs.

        The target's first ``k`` wires are its inputs and the rest start in
        ``|0>``.  Its map from the inputs to its outputs must equal ``E`` on
        each input, bundle by bundle, up to one global phase.  The map is a
        ``2^width x 2^k`` matrix, so it has the state limit.
        """
        try:
            source = rule["source"]
            inputs = int(source["inputs"])
            code = source["encoding"]
            width = int(rule["target"]["width"])
            if width > self.max_state_qubits:
                raise ValueError(f"encoding width {width} exceeds state limit {self.max_state_qubits}")
            if inputs < 1 or len(rule["target"]["outputs"]) != inputs * int(code["physical_qubits"]):
                raise ValueError("an encoder must return one bundle per input")
            basis = _code_basis(code)
            expected = np.ones((1, 1), dtype=complex)
            for _ in range(inputs):
                expected = np.kron(expected, basis)
            branches = _instrument_branches(rule["target"], inputs, max_qubits=self.max_state_qubits)
            if len(branches) != 1:
                raise ValueError("an encoder measures nothing")
            ((_, applied),) = branches
        except (KeyError, TypeError, ValueError) as exc:
            return {**common, "status": "UNSUPPORTED", "detail": str(exc)}
        overlap = np.vdot(applied, expected)
        phase = overlap / abs(overlap) if abs(overlap) else 1.0
        error = float(np.abs(expected - phase * applied).max())
        if error > self.atol:
            return {
                **common,
                "status": "REFUTED",
                "detail": f"the target does not encode every state (error {error:.6g})",
            }
        return {**common, "status": "VERIFIED", "detail": f"the encoder's map, up to global phase, error {error:.6g}"}

    def check_fixup(self, rule: Mapping[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        """Check that every possible branch of a fixup applies the source.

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
        if rule.get("kind") == "encoder":
            return self.check_encoder(rule, common)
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


verify_rule.supported_rule_kinds = ("gate", "fixup", "preparation", "encoder")


__all__ = ["MatrixVerifier", "circuit_matrix", "verify_rule"]
