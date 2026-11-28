"""Check stabilizer encodings with signed Pauli operations in Pauliverse."""

from importlib.metadata import version

from paulimer import (
    CliffordUnitary, OutcomeSpecificSimulation, PauliGroup, SparsePauli, UnitaryOpcode,
)

_H = 2**-0.5
_GATES = {
    "cliffords.x": (UnitaryOpcode.X, ((0, 1), (1, 0))),
    "cliffords.y": (UnitaryOpcode.Y, ((0, -1j), (1j, 0))),
    "cliffords.z": (UnitaryOpcode.Z, ((1, 0), (0, -1))),
    "cliffords.h": (UnitaryOpcode.Hadamard, ((_H, _H), (_H, -_H))),
    "cliffords.s": (UnitaryOpcode.SqrtZ, ((1, 0), (0, 1j))),
    "cliffords.cx": (UnitaryOpcode.ControlledX, ((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 0, 1), (0, 0, 1, 0))),
    "cliffords.cz": (UnitaryOpcode.ControlledZ, ((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, -1))),
    "qstack.swap": (UnitaryOpcode.Swap, ((1, 0, 0, 0), (0, 0, 1, 0), (0, 1, 0, 0), (0, 0, 0, 1))),
}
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


def _apply_gate(sim, gate, layout, *, conjugate=False):
    name = gate["name"]
    if name not in _GATES:
        raise ValueError(f"unsupported gate {name}")
    opcode, expected = _GATES[name]
    matrix = tuple(tuple(complex(*entry) for entry in row) for row in gate["matrix"])
    wires = gate["wires"]
    if matrix != expected or gate["parameters"]:
        raise ValueError(f"unsupported semantics for {name}")
    arity = len(expected).bit_length() - 1
    if (len(wires) != arity or len(set(wires)) != arity
            or any(type(i) is not int or not 0 <= i < len(layout) for i in wires)):
        raise ValueError(f"invalid wires for {name}")
    # Conjugating Y changes only a global phase.
    if conjugate and name == "cliffords.s":
        opcode = UnitaryOpcode.SqrtZInv
    sim.apply_unitary(opcode, [layout[i] for i in wires])


def _bell_input(width, code, encoder, logical_width):
    n = code["physical_qubits"]
    if width < n * logical_width or logical_width < 1:
        raise ValueError("circuit has the wrong encoded input width")
    refs = tuple(range(width, width + logical_width))
    sim = OutcomeSpecificSimulation.with_zero_samples(width + logical_width)
    for i, ref in enumerate(refs):
        sim.apply_clifford(encoder, [*range(i * n, (i + 1) * n), ref])
    return sim, refs


def _bell_mismatch(sim, code, outputs, refs):
    n = code["physical_qubits"]
    if len(outputs) != n * len(refs):
        raise ValueError("circuit has the wrong encoded output width")
    for i, ref in enumerate(refs):
        for generator in _bell_generators(code, outputs[i * n:(i + 1) * n], ref):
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


class _UnassignedCase(Exception):
    def __init__(self, key, labels):
        self.key, self.labels = key, labels


def _run(sim, operations, width, samples, policy):
    outcomes = []
    selected = {}
    random_index = 0
    for index, op in enumerate(operations):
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
        else:
            bits = _bit_string(outcomes, op["outcomes"])
            key = op["symbol"], bits
            if key not in policy:
                raise _UnassignedCase(key, op["cases"])
            label = policy[key]
            record = op["cases"].get(label)
            if record is None:
                raise ValueError(f"selector @{key[0]} has inconsistent case labels")
            for gate in record["circuit"]["gates"]:
                _apply_gate(sim, gate, op["wires"])
            selected[index] = label
    return outcomes, selected


def _bit_string(outcomes, indices):
    return "".join(str(outcomes[i]) for i in indices)


def _branches(start, target, policy):
    pending = [()]
    while pending:
        samples = pending.pop()
        if len(samples) > 12:
            raise ValueError("instrument exceeds the supported number of independent measurement bits")
        sim, refs = start()
        try:
            outcomes, selected = _run(sim, target["operations"], target["width"], samples, policy)
        except _RandomMeasurement:
            pending.extend(((*samples, True), (*samples, False)))
        else:
            yield sim, refs, outcomes, selected


def _allocation(rule, code):
    target = rule["target"]
    sim = OutcomeSpecificSimulation.with_zero_samples(target["width"])
    _run(sim, target["operations"], target["width"], (), {})
    for word in (*code["stabilizers"], code["logical_z"]):
        if not sim.is_stabilizer(_pauli(word, target["outputs"])):
            return dict(status="REFUTED", detail=f"prepared state fails signed stabilizer {word}")
    return dict(status="VERIFIED", detail="prepared encoded logical zero")


def _measurement(rule, code, encoder):
    target, decoder = rule["target"], rule["decoder"]
    start = lambda: _bell_input(target["width"], code, encoder, 1)
    decoded = {}
    for sim, (ref,), outcomes, _ in _branches(start, target, {}):
        bits = _bit_string(outcomes, decoder["outcomes"])
        if sim.is_stabilizer(SparsePauli(f"Z_{ref}")):
            decoded[bits] = 0
        elif sim.is_stabilizer(SparsePauli(f"-Z_{ref}")):
            decoded[bits] = 1
        else:
            return dict(status="REFUTED", detail=f"raw outcome {bits} cannot distinguish logical Z")
    return dict(
        status="VERIFIED",
        detail="each reachable physical measurement identifies one logical Z outcome",
        obligations=[dict(kind="decoder", symbol=decoder["symbol"], outcomes=decoded)],
    )


def _fixup(rule, code, encoder):
    source, target = rule["source"], rule["target"]

    def start():
        sim, refs = _bell_input(target["width"], code, encoder, source["width"])
        for gate in source["gates"]:
            _apply_gate(sim, gate, refs, conjugate=True)
        return sim, refs

    # Find one selector table that works across every reachable noiseless branch.
    pending = [{}]
    attempts = 0
    mismatch = None
    unsupported = None
    while pending:
        policy = pending.pop()
        attempts += 1
        if attempts > 1024:
            raise ValueError("fixup exceeds the supported number of selector assignments")
        selected = set()
        try:
            for sim, refs, _, cases in _branches(start, target, policy):
                mismatch = _bell_mismatch(sim, code, target["outputs"], refs)
                if mismatch:
                    break
                selected.update(cases.items())
            else:
                return _fixup_verdict(rule, policy, selected)
        except _UnassignedCase as choice:
            pending.extend({**policy, choice.key: label} for label in reversed(choice.labels))
        except ValueError as exc:
            unsupported = exc
    if unsupported is not None:
        raise unsupported
    return dict(status="REFUTED", detail=f"no selector table preserves the logical operation: {mismatch}")


def _fixup_verdict(rule, policy, selected):
    tables = {}
    for (symbol, bits), label in policy.items():
        tables.setdefault(symbol, {})[bits] = label
    cases = []
    for index, op in enumerate(rule["target"]["operations"]):
        for label, case in op.get("cases", {}).items():
            verified = (index, label) in selected
            cases.append(dict(
                selector=op["symbol"], label=label, kernel=case["kernel"],
                status="VERIFIED" if verified else "UNSUPPORTED",
                detail="verified in a reachable noiseless branch" if verified else "case needs an error tag",
            ))
    return dict(
        status="VERIFIED",
        detail="all reachable noiseless branches implement the logical operation",
        obligations=[dict(kind="selector", symbol=symbol, outcomes=outcomes) for symbol, outcomes in tables.items()],
        covered_kernels=rule["helpers"],
        cases=cases,
    )


def verify_rule(rule):
    """Entry point for gate, allocation, measurement, and fixup rules."""
    verdict = dict(rule=rule["id"], backend="pauliverse", backend_version=version("paulimer"))
    try:
        code = rule.get("encoding", _IDENTITY)
        encoder = _encoding_clifford(code)
        kind = rule.get("kind", "gate")
        if kind == "gate":
            return {**verdict, **_gate_rule(rule, code, encoder)}
        if kind == "allocation":
            return {**verdict, **_allocation(rule, code)}
        if kind == "measurement":
            return {**verdict, **_measurement(rule, code, encoder)}
        if kind == "fixup":
            return {**verdict, **_fixup(rule, code, encoder)}
        raise ValueError(f"unsupported rule kind {kind}")
    except (KeyError, TypeError, IndexError, ValueError) as error:
        return dict(verdict, status="UNSUPPORTED", detail=str(error))


verify_rule.supported_encodings = ("identity", "stabilizer")
verify_rule.supported_rule_kinds = ("gate", "allocation", "measurement", "fixup")
