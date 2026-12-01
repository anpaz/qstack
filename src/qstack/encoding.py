"""Portable stabilizer specification for a single logical qubit."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from xdsl.ir import Attribute

from qstack.dialect import QubitType


@dataclass(frozen=True)
class Encoding:
    """Signed Pauli words in bundle order (leftmost letter is wire zero)."""

    physical_qubits: int
    stabilizers: tuple[str, ...]
    logical_x: str
    logical_z: str

    def __post_init__(self) -> None:
        n = self.physical_qubits
        if type(n) is not int or n < 1 or len(self.stabilizers) != n - 1:
            raise ValueError("one logical qubit requires n - 1 stabilizers")
        for word in (*self.stabilizers, self.logical_x, self.logical_z):
            if len(word) != n + 1 or word[0] not in "+-" or set(word[1:]) - set("IXYZ"):
                raise ValueError(f"invalid signed Pauli word {word!r} for width {n}")

    @classmethod
    def identity(cls) -> Encoding:
        return cls(1, (), "+X", "+Z")

    @property
    def is_identity(self) -> bool:
        return self == self.identity()

    def map_types(self, source_types: Sequence[Attribute]) -> tuple[Attribute, ...]:
        """Expand each source qubit into its ordered bundle of physical qubits."""
        if self.physical_qubits == 1:
            return tuple(source_types)
        return tuple(
            typ for typ in source_types for _ in range(self.physical_qubits if isinstance(typ, QubitType) else 1)
        )

    def encode_state(self, state: np.ndarray) -> np.ndarray:
        """Encode a state of ``k`` logical qubits into ``k`` bundles of physical qubits.

        Logical zero is the code state that every stabilizer and logical Z fix,
        up to a global phase, and logical one is logical X applied to it.
        Wire zero is the most significant bit, as in a gate's matrix.
        """
        state = np.asarray(state, dtype=complex).reshape(-1)
        logical_qubits = int(np.log2(len(state)))
        if len(state) != 2**logical_qubits:
            raise ValueError("a state has a power-of-two length")
        dimension = 2**self.physical_qubits
        projector = np.eye(dimension, dtype=complex)
        for word in (*self.stabilizers, self.logical_z):
            projector = projector @ (np.eye(dimension) + _pauli_matrix(word)) / 2
        column = next(column for column in projector.T if np.linalg.norm(column) > 1e-9)
        zero = column / np.linalg.norm(column)
        bundles = (zero, _pauli_matrix(self.logical_x) @ zero)
        encoded = np.zeros(dimension**logical_qubits, dtype=complex)
        for index, amplitude in enumerate(state):
            if amplitude:
                term = np.ones(1, dtype=complex)
                for bit in format(index, f"0{logical_qubits}b") if logical_qubits else "":
                    term = np.kron(term, bundles[int(bit)])
                encoded += amplitude * term
        return encoded

    @classmethod
    def from_dict(cls, data: dict) -> Encoding:
        return cls(data["physical_qubits"], tuple(data["stabilizers"]), data["logical_x"], data["logical_z"])


_PAULIS = {
    "I": np.eye(2, dtype=complex),
    "X": np.array([[0, 1], [1, 0]], dtype=complex),
    "Y": np.array([[0, -1j], [1j, 0]], dtype=complex),
    "Z": np.array([[1, 0], [0, -1]], dtype=complex),
}


def _pauli_matrix(word: str) -> np.ndarray:
    """The matrix of a signed Pauli word, wire zero the most significant."""
    matrix = np.ones((1, 1), dtype=complex)
    for letter in word[1:]:
        matrix = np.kron(matrix, _PAULIS[letter])
    return -matrix if word[0] == "-" else matrix
