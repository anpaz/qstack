"""Portable stabilizer specification for a single logical qubit."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

import numpy as np
import stim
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


# The diagonal gate V on wire 0, by the sign and the Pauli (1 = X, 2 = Y) of U^† X_L U there.
_SEED = {(1, 1): (), (-1, 1): ("Z",), (1, 2): ("S",), (-1, 2): ("S", "Z")}
ENCODER_GATES = ("H", "S", "Z", "CX")


@cache
def encoder(encoding: Encoding) -> tuple[tuple[str, tuple[int, ...]], ...]:
    """Gates ``V`` then ``U`` that take wire 0's state, with ``|0>`` on the rest, to its encoding.

    ``U`` is a Clifford with ``U Z_0 U^† = Z_L`` and ``U Z_i U^† = S_i`` for
    each stabilizer, so it takes ``|0>|0...0>`` to logical zero.  stim
    synthesizes it from those images and chooses the image of ``X_0`` itself:
    ``U^† X_L U`` is ``±X`` or ``±Y`` on wire 0, times ``Z`` on other wires,
    which fix ``|0...0>``.  ``V`` is the diagonal gate that turns ``|1>`` into
    that Pauli applied to ``|0>``, so ``U V (|psi>|0...0>) = E|psi>`` for every
    ``|psi>``.  Each gate is ``(name, wires)``, with names from
    ``ENCODER_GATES``.
    """
    images = [stim.PauliString(word) for word in (encoding.logical_z, *encoding.stabilizers)]
    tableau = stim.Tableau.from_stabilizers(images)
    logical_x = tableau.inverse()(stim.PauliString(encoding.logical_x))
    gates: list[tuple[str, tuple[int, ...]]] = [(gate, (0,)) for gate in _SEED[int(logical_x.sign.real), logical_x[0]]]
    for instruction in tableau.to_circuit("elimination"):
        targets = tuple(target.value for target in instruction.targets_copy())
        arity = 2 if instruction.name == "CX" else 1
        if instruction.name not in ENCODER_GATES:
            raise ValueError(f"the synthesized encoder uses {instruction.name}, which is not one of {ENCODER_GATES}")
        gates.extend((instruction.name, targets[i : i + arity]) for i in range(0, len(targets), arity))
    return tuple(gates)


def _solve_gf2(rows: np.ndarray, rhs: np.ndarray) -> np.ndarray | None:
    """A vector ``x`` with ``rows @ x == rhs`` over GF(2), or ``None`` if there is none."""
    matrix = np.concatenate((rows % 2, (rhs % 2)[:, None]), axis=1).astype(np.uint8)
    columns = rows.shape[1]
    pivots = []
    row = 0
    for column in range(columns):
        candidates = np.nonzero(matrix[row:, column])[0]
        if not len(candidates):
            continue
        pivot = row + candidates[0]
        matrix[[row, pivot]] = matrix[[pivot, row]]
        for other in range(len(matrix)):
            if other != row and matrix[other, column]:
                matrix[other] ^= matrix[row]
        pivots.append(column)
        row += 1
        if row == len(matrix):
            break
    if matrix[row:, columns].any():
        return None
    solution = np.zeros(columns, dtype=np.uint8)
    for index, column in enumerate(pivots):
        solution[column] = matrix[index, columns]
    return solution


def _null_space_gf2(rows: np.ndarray) -> list[np.ndarray]:
    """A basis of the vectors ``x`` with ``rows @ x == 0`` over GF(2), in a fixed order."""
    matrix = (rows % 2).astype(np.uint8)
    columns = rows.shape[1]
    pivots: list[int] = []
    row = 0
    for column in range(columns):
        if row == len(matrix):
            break
        candidates = np.nonzero(matrix[row:, column])[0]
        if not len(candidates):
            continue
        pivot = row + candidates[0]
        matrix[[row, pivot]] = matrix[[pivot, row]]
        for other in range(len(matrix)):
            if other != row and matrix[other, column]:
                matrix[other] ^= matrix[row]
        pivots.append(column)
        row += 1
    basis = []
    for free in (column for column in range(columns) if column not in pivots):
        vector = np.zeros(columns, dtype=np.uint8)
        vector[free] = 1
        for index, column in enumerate(pivots):
            vector[column] = matrix[index, free]
        basis.append(vector)
    return basis


def _parts(word: str) -> tuple[np.ndarray, np.ndarray]:
    """The X and Z parts of a Pauli word, as bit vectors over its wires."""
    letters = word[1:] if word[0] in "+-" else word
    x = np.array([letter in "XY" for letter in letters], dtype=np.uint8)
    z = np.array([letter in "ZY" for letter in letters], dtype=np.uint8)
    return x, z


@cache
def destabilizers(encoding: Encoding) -> tuple[str, ...]:
    """For each stabilizer, a Pauli that anticommutes with it alone and commutes with logical X and Z.

    Applying one flips the sign of its stabilizer and leaves every other
    stabilizer and the logical state alone, so it fixes a check measured as
    ``-1``.  A Z-type stabilizer gets an X-type Pauli and an X-type one a
    Z-type Pauli when there is one; otherwise any Pauli that does the job.
    """
    words = (*encoding.stabilizers, encoding.logical_x, encoding.logical_z)
    n = encoding.physical_qubits
    # The commutation of (x, z) with a word (wx, wz) is x.wz + z.wx, a row (wz, wx) over (x, z).
    rows = np.array([np.concatenate(_parts(word)[::-1]) for word in words], dtype=np.uint8)
    result = []
    for index, stabilizer in enumerate(encoding.stabilizers):
        rhs = np.zeros(len(words), dtype=np.uint8)
        rhs[index] = 1
        x, z = _parts(stabilizer)
        attempts = []
        if not x.any():
            attempts.append(slice(0, n))  # X-type: only x varies
        if not z.any():
            attempts.append(slice(n, 2 * n))  # Z-type: only z varies
        attempts.append(slice(0, 2 * n))
        for columns in attempts:
            solution = _solve_gf2(rows[:, columns], rhs)
            if solution is not None:
                full = np.zeros(2 * n, dtype=np.uint8)
                full[columns] = solution
                break
        else:  # pragma: no cover - independent stabilizers and logicals always have one
            raise ValueError(f"stabilizer {stabilizer} has no destabilizer")
        letters = "".join("IXZY"[int(full[q]) + 2 * int(full[n + q])] for q in range(n))
        result.append("+" + letters)
    return tuple(result)


def _word(pauli: stim.PauliString) -> str:
    sign = "-" if pauli.sign == -1 else "+"
    if pauli.sign not in (1, -1):
        raise ValueError("a product of commuting Paulis has a real sign")
    return sign + str(pauli)[1:].replace("_", "I")


def readout_premise(
    encoding: Encoding, gates: Sequence[tuple[np.ndarray, Sequence[int]]]
) -> tuple[str, tuple[str, ...]]:
    """Where logical Z and the stabilizers are, as Z-type words, after the gates a readout applies.

    ``gates`` are the readout's gates, in order, each a matrix and the wires
    it acts on, wire zero the most significant.  The first word is logical Z
    after the gates, times a stabilizer so that it has only Z and I; measuring
    every wire, its parity, flipped by a ``-`` sign, is the logical outcome.
    The others are a basis of the stabilizers that have only Z and I after the
    gates: every word the code produces has even parity under each, or odd
    parity if its sign is ``-``.  Together they are the premise a measurement
    rule states for its decoder.  When no form of logical Z has only Z and I,
    Z measurements cannot read it, and this raises ``ValueError``.
    """
    tableau = stim.Tableau(encoding.physical_qubits)
    for matrix, wires in gates:
        tableau.append(stim.Tableau.from_unitary_matrix(np.asarray(matrix), endian="big"), list(wires))
    logical = tableau(stim.PauliString(encoding.logical_z))
    stabilizers = [tableau(stim.PauliString(word)) for word in encoding.stabilizers]
    x_parts = np.array([_parts(str(pauli).replace("_", "I"))[0] for pauli in stabilizers], dtype=np.uint8).reshape(
        len(stabilizers), encoding.physical_qubits
    )
    combination = _solve_gf2(x_parts.T, _parts(str(logical).replace("_", "I"))[0])
    if combination is None:
        raise ValueError("no form of logical Z has only Z and I after the readout's gates")
    for used, stabilizer in zip(combination, stabilizers):
        if used:
            logical *= stabilizer
    z_type = []
    for combination in _null_space_gf2(x_parts.T):
        product = stim.PauliString(encoding.physical_qubits)
        for used, stabilizer in zip(combination, stabilizers):
            if used:
                product *= stabilizer
        z_type.append(_word(product))
    return _word(logical), tuple(z_type)
