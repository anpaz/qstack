"""Check stabilizer encodings with signed Pauli operations in Pauliverse.

A gate is identified by its matrix, not its name.  Conjugating each X and Z
generator by the matrix gives the gate's Clifford tableau, so a Clifford gate
from any dialect is supported and any other matrix is declined.

A select applies, on each branch, the case tagged for the value of its bits.
When every select has one bit, both of its values are tagged, and every case
is a Pauli, one outcome-complete simulation covers every branch at once: each
case is a Pauli conditioned on its bit.  Otherwise each branch is simulated
on its own, and a reachable branch that no case is tagged for is declined.
"""

from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from itertools import product

import numpy as np
from paulimer import (
    CliffordUnitary,
    DensePauli,
    OutcomeCompleteSimulation,
    OutcomeSpecificSimulation,
    PauliGroup,
    SparsePauli,
)

_PAULI_MATRICES = {
    "I": np.eye(2, dtype=complex),
    "X": np.array([[0, 1], [1, 0]], dtype=complex),
    "Y": np.array([[0, -1j], [1j, 0]], dtype=complex),
    "Z": np.array([[1, 0], [0, -1]], dtype=complex),
}
_MAX_GATE_ARITY = 3
_TOLERANCE = 1e-9
_IDENTITY = dict(physical_qubits=1, stabilizers=(), logical_x="+X", logical_z="+Z")


def _pauli(word, wires, reference=None):
    if len(word) != len(wires) + 1 or word[0] not in "+-" or set(word[1:]) - set("IXYZ"):
        raise ValueError(f"invalid signed Pauli word {word!r}")
    terms = [f"{letter}_{wire}" for letter, wire in zip(word[1:], wires) if letter != "I"]
    if reference is not None:
        terms.append(reference)
    if not terms:
        raise ValueError("identity is not an independent code generator")
    return SparsePauli(("-" if word[0] == "-" else "") + " ".join(terms))


def _bell_generators(code, data, reference):
    return [
        *(_pauli(word, data) for word in code["stabilizers"]),
        _pauli(code["logical_x"], data, f"X_{reference}"),
        _pauli(code["logical_z"], data, f"Z_{reference}"),
    ]


def _encoding_clifford(code):
    n = code["physical_qubits"]
    if type(n) is not int or n < 1 or len(code["stabilizers"]) != n - 1:
        raise ValueError("invalid stabilizer count or code width")
    generators = _bell_generators(code, range(n), n)
    group = PauliGroup(generators)
    if not group.is_stabilizer_group or group.binary_rank != n + 1:
        raise ValueError("code and logical Paulis do not define a unique encoded Bell state")
    return CliffordUnitary.group_encoding_clifford_of(generators, n + 1)


def _word_matrix(word):
    """Return the matrix of a Pauli word; wire zero is the most significant index."""
    result = np.eye(1, dtype=complex)
    for letter in word:
        result = np.kron(result, _PAULI_MATRICES[letter])
    return result


@lru_cache(maxsize=None)
def _clifford_of(matrix):
    """Return the Clifford that acts on Paulis as ``matrix`` does by conjugation.

    ``matrix`` is a tuple of rows of complex entries in standard operand order.
    The image of each X and Z generator must be a single signed Pauli word;
    otherwise the gate is not a Clifford.  A global phase cancels.
    """
    u = np.array(matrix, dtype=complex)
    dim = len(matrix)
    arity = dim.bit_length() - 1
    if u.shape != (dim, dim) or dim != 2**arity or not 1 <= arity <= _MAX_GATE_ARITY:
        raise ValueError(f"gate matrix must be 2^k by 2^k with 1 <= k <= {_MAX_GATE_ARITY}")
    if not np.allclose(u @ u.conj().T, np.eye(dim), atol=_TOLERANCE):
        raise ValueError("gate matrix is not unitary")
    words = ["".join(letters) for letters in product("IXYZ", repeat=arity)]
    images = []
    for wire in range(arity):
        for letter in "XZ":
            generator = "".join(letter if i == wire else "I" for i in range(arity))
            image = u @ _word_matrix(generator) @ u.conj().T
            terms = [
                (word, coefficient)
                for word in words
                if abs(coefficient := np.trace(_word_matrix(word).conj().T @ image) / dim) > _TOLERANCE
            ]
            if len(terms) != 1:
                raise ValueError("not a Clifford gate")
            word, coefficient = terms[0]
            if abs(coefficient.imag) > _TOLERANCE or abs(abs(coefficient.real) - 1) > _TOLERANCE:
                raise ValueError("not a Clifford gate")
            images.append(DensePauli(("-" if coefficient.real < 0 else "") + word))
    # Conjugation by a unitary preserves commutation, so the images form a valid tableau.
    return CliffordUnitary.from_images(images)


def _apply_gate(sim, gate, layout, *, conjugate=False):
    """Apply a gate by its matrix, or its complex conjugate when ``conjugate``.

    The matrix already includes any gate parameters, so the name and the
    parameters are not consulted.
    """
    matrix = tuple(
        tuple(complex(*entry).conjugate() if conjugate else complex(*entry) for entry in row) for row in gate["matrix"]
    )
    clifford = _clifford_of(matrix)
    wires = gate["wires"]
    arity = clifford.qubit_count
    if (
        len(wires) != arity
        or len(set(wires)) != arity
        or any(type(i) is not int or not 0 <= i < len(layout) for i in wires)
    ):
        raise ValueError(f"invalid wires for {gate['name']}")
    sim.apply_clifford(clifford, [layout[i] for i in wires])


def _simulation(kind, width):
    """A simulation of ``width`` qubits in ``|0...0>``, outcome-specific or outcome-complete."""
    if kind is OutcomeCompleteSimulation:
        return OutcomeCompleteSimulation(width)
    return OutcomeSpecificSimulation.with_zero_samples(width)


def _bell_input(width, code, encoder, logical_width, kind=OutcomeSpecificSimulation):
    n = code["physical_qubits"]
    if width < n * logical_width or logical_width < 1:
        raise ValueError("circuit has the wrong encoded input width")
    refs = tuple(range(width, width + logical_width))
    sim = _simulation(kind, width + logical_width)
    for i, ref in enumerate(refs):
        sim.apply_clifford(encoder, [*range(i * n, (i + 1) * n), ref])
    return sim, refs


def _bell_mismatch(sim, code, outputs, refs):
    n = code["physical_qubits"]
    if len(outputs) != n * len(refs):
        raise ValueError("circuit has the wrong encoded output width")
    for i, ref in enumerate(refs):
        for generator in _bell_generators(code, outputs[i * n : (i + 1) * n], ref):
            if not sim.is_stabilizer(generator):
                return f"encoded Bell stabilizer {generator} is not preserved"
    return None


def _gate_rule(rule, code, encoder):
    source, target = rule["source"], rule["target"]
    width = target["width"]
    sim, refs = _bell_input(width, code, encoder, source["width"])
    for gate in source["gates"]:
        _apply_gate(sim, gate, refs, conjugate=True)
    for gate in target["gates"]:
        _apply_gate(sim, gate, range(width))
    mismatch = _bell_mismatch(sim, code, tuple(range(width)), refs)
    if mismatch:
        return dict(status="REFUTED", detail=mismatch)
    return dict(status="VERIFIED", detail="all signed encoded Bell stabilizers preserved")


class _RandomMeasurement(Exception):
    pass


def _claimed_case(select, values):
    """The case of a select tagged for the given values of its bits, if one is."""
    for case in select["cases"]:
        for claim in case["claims"]:
            if all(values[bit] == value for bit, value in claim):
                return case
    return None


def _pauli_letter(gate):
    """The Pauli a one-qubit gate is, up to a phase, or ``None``."""
    if len(gate["wires"]) != 1:
        return None
    u = np.array([[complex(*entry) for entry in row] for row in gate["matrix"]], dtype=complex)
    for letter in "IXYZ":
        p = _PAULI_MATRICES[letter]
        overlap = np.trace(p.conj().T @ u) / 2
        if abs(abs(overlap) - 1) < _TOLERANCE and np.allclose(u, overlap * p, atol=_TOLERANCE):
            return letter
    return None


def _case_pauli(case, wires):
    """The Pauli a case applies on the instrument's wires, up to a phase, or ``None`` if it is not one."""
    letters = {}
    for gate in case["circuit"]["gates"]:
        letter = _pauli_letter(gate)
        if letter is None:
            return None
        wire = wires[gate["wires"][0]]
        # Products of Paulis on one wire stay Paulis; the phase is global to the branch.
        _, letters[wire] = _TIMES[letters.get(wire, "I"), letter]
    terms = [f"{letter}_{wire}" for wire, letter in sorted(letters.items()) if letter != "I"]
    return SparsePauli(" ".join(terms)) if terms else None


def _symbolic(target):
    """Whether every select can be applied as Paulis conditioned on its one bit."""
    for op in target["operations"]:
        if "cases" not in op:
            continue
        if len(op["outcomes"]) != 1:
            return False
        if any(_claimed_case(op, (value,)) is None for value in (0, 1)):
            return False
        for case in op["cases"]:
            if case["claims"] and any(_pauli_letter(gate) is None for gate in case["circuit"]["gates"]):
                return False
    return True


def _run_symbolic(sim, operations, width):
    """Apply an instrument to an outcome-complete simulation; each select becomes conditional Paulis."""
    outcomes = []
    for op in operations:
        if "matrix" in op:
            _apply_gate(sim, op, range(width))
        elif "wire" in op:
            outcomes.append(sim.measure(SparsePauli(f"Z_{op['wire']}")))
        elif "cases" in op:
            (index,) = op["outcomes"]
            for value in (0, 1):
                pauli = _case_pauli(_claimed_case(op, (value,)), op["wires"])
                if pauli is not None:
                    sim.apply_conditional_pauli(pauli, [outcomes[index]], parity=bool(value))
        else:
            raise ValueError("instrument operations must be gates, measurements or selects")


def _run(sim, operations, width, samples):
    """Apply an instrument on the branch the samples pick, applying each select's tagged case.

    A random measurement is steered to its sample without branching; a
    deterministic one keeps its true bit.  A select whose bits have a value
    no case is tagged for is declined.
    """
    outcomes = []
    random_index = 0
    for op in operations:
        if "matrix" in op:
            _apply_gate(sim, op, range(width))
        elif "wire" in op:
            # A signed observable and a zero sample select the desired
            # eigenstate. Deterministic results still return their true bit.
            sample = samples[random_index] if random_index < len(samples) else False
            pauli = SparsePauli(f"{'-' if sample else ''}Z_{op['wire']}")
            outcome = sim.measure(pauli)
            if sim.outcome_introduces_branch_bit[outcome]:
                if random_index == len(samples):
                    raise _RandomMeasurement
                random_index += 1
            outcomes.append(int(sim.outcome_vector[outcome] ^ sample))
        elif "cases" in op:
            values = tuple(outcomes[index] for index in op["outcomes"])
            case = _claimed_case(op, values)
            if case is None:
                bits = "".join(map(str, values))
                raise ValueError(f"no case of @{op['symbol']} is tagged for its bits {bits}")
            for gate in case["circuit"]["gates"]:
                _apply_gate(sim, gate, op["wires"])
        else:
            raise ValueError("instrument operations must be gates, measurements or selects")
    return outcomes


def _branches(start, target):
    """Yield a simulation, its references and a branch label for runs covering every branch.

    One outcome-complete run covers them all when the selects allow it, and
    its label is empty; otherwise each branch runs on its own.
    """
    if _symbolic(target):
        sim, refs = start(OutcomeCompleteSimulation)
        _run_symbolic(sim, target["operations"], target["width"])
        yield sim, refs, ""
        return
    pending = [()]
    while pending:
        samples = pending.pop()
        if len(samples) > 12:
            raise ValueError("instrument exceeds the supported number of independent measurement bits")
        sim, refs = start(OutcomeSpecificSimulation)
        try:
            outcomes = _run(sim, target["operations"], target["width"], samples)
        except _RandomMeasurement:
            pending.extend(((*samples, True), (*samples, False)))
        else:
            yield sim, refs, f" on measurement outcome {''.join(map(str, outcomes))}" if outcomes else ""


# The product of two Pauli letters: (power of i, letter).
_TIMES = {
    **{(a, "I"): (0, a) for a in "IXYZ"},
    **{("I", a): (0, a) for a in "XYZ"},
    **{(a, a): (0, "I") for a in "XYZ"},
    ("X", "Y"): (1, "Z"),
    ("Y", "X"): (3, "Z"),
    ("Y", "Z"): (1, "X"),
    ("Z", "Y"): (3, "X"),
    ("Z", "X"): (1, "Y"),
    ("X", "Z"): (3, "Y"),
}


def _product(left, right):
    """Multiply two signed Pauli words on the same wires: return (power of i, letters)."""
    power = (0 if left[0] == "+" else 2) + (0 if right[0] == "+" else 2)
    letters = []
    for a, b in zip(left[1:], right[1:], strict=True):
        extra, letter = _TIMES[a, b]
        power += extra
        letters.append(letter)
    return power % 4, "".join(letters)


def _encoded(word, code):
    """Encode a signed logical Pauli word, one bundle of the code per logical qubit."""
    n = code["physical_qubits"]
    # Y = i X Z, so Y_L = i X_L Z_L; X_L and Z_L anticommute, so this is Hermitian.
    power, letters = _product(code["logical_x"], code["logical_z"])
    if (power + 1) % 2:
        raise ValueError("logical X and logical Z must anticommute")
    images = {
        "I": "+" + "I" * n,
        "X": code["logical_x"],
        "Y": ("+" if (power + 1) % 4 == 0 else "-") + letters,
        "Z": code["logical_z"],
    }
    negative = word[0] == "-"
    bundles = []
    for letter in word[1:]:
        image = images[letter]
        negative ^= image[0] == "-"
        bundles.append(image[1:])
    return ("-" if negative else "+") + "".join(bundles)


def _prepared_stabilizers(source):
    """The signed stabilizers of the state a gate-only source prepares from ``|0...0>``, in output order."""
    width, outputs = source["width"], source["outputs"]
    if sorted(outputs) != list(range(width)):
        raise ValueError("a preparation's source must return each of its wires")
    clifford = CliffordUnitary.identity(width)
    for gate in source["operations"]:
        if "matrix" not in gate:
            raise ValueError("a preparation's source may contain only gates")
        matrix = tuple(tuple(complex(*entry) for entry in row) for row in gate["matrix"])
        clifford.left_mul_clifford(_clifford_of(matrix), gate["wires"])
    words = []
    for wire in range(width):
        image = clifford.image_z(wire)
        letters = image.characters
        words.append(("+" if image.phase.real > 0 else "-") + "".join(letters[wire] for wire in outputs))
    return words


def _preparation(rule, code):
    """Check that every reachable branch of the target prepares the source's state in the code.

    The source prepares a stabilizer state from ``|0...0>``: the images of
    each ``Z`` under its Clifford gates.  Encoded in the code, with each
    bundle's stabilizers, those words fix the encoded state up to a phase.
    """
    target = rule["target"]
    logical = _prepared_stabilizers(rule["source"])
    n = code["physical_qubits"]
    if len(target["outputs"]) != n * len(logical):
        raise ValueError("the target must return one bundle per prepared qubit")
    words = [(_encoded(word, code), target["outputs"]) for word in logical]
    for bundle in range(len(logical)):
        wires = target["outputs"][bundle * n : (bundle + 1) * n]
        words.extend((word, wires) for word in code["stabilizers"])

    def start(kind):
        return _simulation(kind, target["width"]), ()

    for sim, _, branch in _branches(start, target):
        for word, wires in words:
            if not sim.is_stabilizer(_pauli(word, wires)):
                return dict(status="REFUTED", detail=f"prepared state fails signed stabilizer {word}{branch}")
    return dict(status="VERIFIED", detail="prepared the source's state in the code")


def _measurement(rule, code, encoder):
    """Check that the parity its decoder's premise states is the logical Z outcome.

    The target applies gates and then measures every wire in Z; a gate never
    acts on a wire already measured, so every measurement can follow every
    gate.  The decoder's premise names a Z-type word over its bits.  After the
    gates, on the encoded Bell state, that word times Z on the reference must
    be a stabilizer: then its parity is the logical outcome on every branch.
    Each stabilizer the premise states must be a stabilizer too, so the words
    it describes are the ones the code produces.  Nothing is enumerated.
    """
    target, decoder = rule["target"], rule["decoder"]
    premise = decoder.get("premise")
    if premise is None:
        raise ValueError("the measurement states no premise for its decoder")
    width = target["width"]
    sim, (ref,) = _bell_input(width, code, encoder, 1)
    measured = []
    for op in target["operations"]:
        if "matrix" in op:
            if any(wire in measured for wire in op["wires"]):
                raise ValueError("a gate acts on a measured wire")
            _apply_gate(sim, op, range(width))
        elif "wire" in op:
            if op["wire"] in measured:
                raise ValueError(f"wire {op['wire']} is measured twice")
            measured.append(op["wire"])
        else:
            raise ValueError("a measurement's target has only gates and measurements")
    if sorted(measured) != list(range(width)):
        raise ValueError("a measurement's target must measure every wire")
    wires = [measured[index] for index in decoder["outcomes"]]
    if not sim.is_stabilizer(_pauli(premise["logical_z"], wires, f"Z_{ref}")):
        return dict(
            status="REFUTED",
            detail=f"after the target's gates, logical Z is not {premise['logical_z']} on the decoder's bits",
        )
    for word in premise["stabilizers"]:
        if not sim.is_stabilizer(_pauli(word, wires)):
            return dict(status="REFUTED", detail=f"{word} on the decoder's bits is not a stabilizer of the code")
    return dict(status="VERIFIED", detail="the parity its decoder's premise states is the logical Z outcome")


def _fixup(rule, code, encoder):
    """Check that a fixup implements its source on every reachable branch.

    Every reachable noiseless branch must leave the encoded Bell generators
    of the source operation in place.
    """
    source, target = rule["source"], rule["target"]

    def start(kind):
        sim, refs = _bell_input(target["width"], code, encoder, source["width"], kind)
        for gate in source["gates"]:
            _apply_gate(sim, gate, refs, conjugate=True)
        return sim, refs

    for sim, refs, branch in _branches(start, target):
        mismatch = _bell_mismatch(sim, code, target["outputs"], refs)
        if mismatch:
            return dict(status="REFUTED", detail=f"{mismatch}{branch}")
    return dict(status="VERIFIED", detail="all reachable noiseless branches implement the logical operation")


def _encoder(rule):
    """Check that a circuit applies a code's encoder ``E`` to every state of its inputs.

    Each input starts in a Bell pair with its own reference qubit, and every
    other wire starts in ``|0>``.  If the circuit applies ``E`` to each input,
    it leaves the encoded Bell state, whose signed generators are the code's
    stabilizers on each bundle and its logical X and Z times X and Z on the
    bundle's reference.  Those generators fix the state up to a global phase,
    so preserving them shows that the circuit applies ``E`` to every state.
    """
    source, target = rule["source"], rule["target"]
    code, inputs = source["encoding"], source["inputs"]
    _encoding_clifford(code)
    width = target["width"]
    if type(inputs) is not int or inputs < 1 or width != code["physical_qubits"] * inputs:
        raise ValueError("an encoder must return each of its wires, one bundle per input")
    sim, refs = _bell_input(width, _IDENTITY, _encoding_clifford(_IDENTITY), inputs)
    for op in target["operations"]:
        if "matrix" not in op:
            raise ValueError("an encoder may contain only gates")
        _apply_gate(sim, op, range(width))
    mismatch = _bell_mismatch(sim, code, target["outputs"], refs)
    if mismatch:
        return dict(status="REFUTED", detail=f"the target does not encode every state: {mismatch}")
    return dict(status="VERIFIED", detail="each input's Bell pair becomes the signed encoded Bell state")


def verify_rule(rule):
    """Entry point for gate, preparation, measurement, encoder, and fixup rules."""
    try:
        backend_version = version("qstack-pauliverse-verifier")
    except PackageNotFoundError:
        backend_version = None
    verdict = dict(rule=rule["id"], backend="pauliverse", backend_version=backend_version)
    try:
        code = rule.get("encoding", _IDENTITY)
        encoder = _encoding_clifford(code)
        kind = rule.get("kind", "gate")
        if kind == "gate":
            return {**verdict, **_gate_rule(rule, code, encoder)}
        if kind == "preparation":
            return {**verdict, **_preparation(rule, code)}
        if kind == "measurement":
            return {**verdict, **_measurement(rule, code, encoder)}
        if kind == "fixup":
            return {**verdict, **_fixup(rule, code, encoder)}
        if kind == "encoder":
            return {**verdict, **_encoder(rule)}
        raise ValueError(f"unsupported rule kind {kind}")
    except (KeyError, TypeError, IndexError, ValueError) as error:
        return dict(verdict, status="UNSUPPORTED", detail=str(error))


verify_rule.supported_encodings = ("identity", "stabilizer")
verify_rule.supported_rule_kinds = ("gate", "preparation", "measurement", "encoder", "fixup")
