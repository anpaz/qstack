"""Noiseless semantics of the unrotated patch and its classical byproducts."""

from dataclasses import replace
from itertools import product

import pytest
import stim

from qstack.dialect.core import KernelOp, SelectOp
from qstack.passes import (
    SurfaceCodeLowering,
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_surface_code,
    lower_t_injection,
)
from qstack.runtime import CallbackRegistry, Machine, StimQPU
from qstack.surface import compile_qasm
import qstack.verification.builder as builder
import qstack.verification.witness_check as witness_check
from qstack.compilation import CompilationResult
from qstack.verification import installed_rule_backends
from qstack.verification.patterns import pattern_circuit
from qstack.verification.verifier import _check_step
from tests.support import prepare_one_example

_ALL_GATES = """QSTACKQASM 0.1; include "qstack/cliffords.inc";
        def gates(qubit a, qubit b) { x a; y a; z a; h a; s a; cx a,b; }
        def main() {}"""


def bell(basis):
    rotations = "h q[0]; h q[1];" if basis == "X" else ""
    return compile_qasm(f"""QSTACKQASM 0.1;
        include "qstack/cliffords.inc";
        qubit[2] q; bit[2] b;
        h q[0]; cx q[0],q[1]; {rotations}
        measure q[0] -> b[0]; measure q[1] -> b[1];""")


@pytest.mark.parametrize("basis", ["Z", "X"])
def test_atom_bell_with_projected_preparation_and_repeated_rounds(basis):
    code = SurfaceCodeLowering(3)
    registry = CallbackRegistry()
    bits = []

    @registry.selector("surface_d3:fix_check")
    def fix_check(observed):
        bits.append(observed[0])
        return ("done", "fixup")[observed[0]]

    step = lower_surface_code(inject_syndrome_extraction(bell(basis)), registry, distance=3)
    atoms = lower_cliffords_to_atoms(step)
    assert not any(op.name.startswith(("qec.", "cliffords.")) for op in atoms.module.walk())
    for select in (op for op in atoms.module.walk() if isinstance(op, SelectOp)):
        assert list(select.cases.data) == ["done", "fixup"] and len(select.bit_operands) == 1

    outcomes = set()
    checks = len(code.checks.z_checks) + len(code.checks.x_checks)
    preparation = 2 * len(code.checks.x_checks)
    for seed in range(8):
        bits.clear()
        outcomes.add(tuple(Machine(num_qubits=28, registry=registry, seed=seed, qpu="stim").single_shot(atoms)))
        # Preparing both patches measures their X checks, which are random; every later check gives 0.
        rounds = 7 if basis == "X" else 5
        assert len(bits) == preparation + rounds * checks
        assert 0 < sum(bits) <= preparation
    assert outcomes == {(0, 0), (1, 1)}


def require_pauliverse():
    if "pauliverse" not in {b.name for b in installed_rule_backends()}:
        pytest.skip("install ./verifiers/pauliverse")


@pytest.mark.parametrize("distance", [3, 5])
def test_all_signed_logical_gates(distance):
    require_pauliverse()
    source = compile_qasm(_ALL_GATES)
    step = lower_surface_code(source, CallbackRegistry(), distance=distance)
    assert step.witness.encoding.physical_qubits == distance**2 + (distance - 1) ** 2
    assert _check_step(step, cache=False).status == "VERIFIED"


def test_logical_generators_transform_exactly():
    """Equality of physical Pauli words checks all check signs simultaneously."""
    code = SurfaceCodeLowering(3)
    n = code.encoding.physical_qubits
    edge_x = stim.PauliString(n)
    edge_z = stim.PauliString(n)
    for site in code.logical_x:
        edge_x[n - 1 - site] = "X"
    for site in code.logical_z:
        edge_z[n - 1 - site] = "Z"
    words = [stim.PauliString(n), edge_x, 1j * edge_x * edge_z, edge_z]

    def expand(logical):
        physical = stim.PauliString(0)
        for letter in logical:
            physical += words[letter]
        return physical * logical.sign

    def tableau(pattern):
        circuit = pattern_circuit(pattern)
        result = stim.Tableau(circuit.width)
        for gate in circuit.gates:
            local = stim.Tableau.from_unitary_matrix(gate.array(), endian="big")
            result.append(local, gate.wires)
        return result

    source = compile_qasm(_ALL_GATES)
    for rule in code.run(source).witness.rules:
        if rule.kind == "gate":
            logical, physical = tableau(rule.source), tableau(rule.target)
            for i in range(len(logical)):
                for letter in "XZ":
                    generator = stim.PauliString(len(logical))
                    generator[i] = letter
                    assert physical(expand(generator)) == expand(logical(generator))


def test_distance_two_is_not_supported():
    with pytest.raises(ValueError, match="at least 3"):
        SurfaceCodeLowering(2)


def test_read_z_is_the_parity_under_logical_z_and_the_readout_premises_it():
    code = SurfaceCodeLowering(3)
    registry = CallbackRegistry()
    code.register_callbacks(registry)
    read_z = registry.get_decoder("surface_d3.1:read_z")
    assert not read_z.stateful
    width = code.encoding.physical_qubits
    for bits in product((0, 1), repeat=width):
        assert read_z.function(bits) == sum(bits[q] for q in code.logical_z) % 2
    program = compile_qasm("""QSTACKQASM 0.1; include "qstack/cliffords.inc";
        qubit[1] q; bit[1] c; measure q[0] -> c[0];""")
    (measurement,) = (rule for rule in code.run(program).witness.rules if rule.kind == "measurement")
    assert measurement.decoder_premise.logical_z == code.encoding.logical_z
    assert len(measurement.decoder_premise.stabilizers) == len(code.checks.z_checks)


def test_projected_zero_in_every_preparation_branch():
    code = SurfaceCodeLowering(3)
    n = code.encoding.physical_qubits
    checks = len(code.checks.x_checks)

    class BranchQPU(StimQPU):
        def measure(self, wire):
            forced = next(self.branch, None)
            if forced is not None:
                self._sim.postselect_z(wire, desired_value=bool(forced))
            elif not self.peeked:
                # The first data measurement: the patch must hold exactly logical zero.
                self.peeked = True
                for signed in (*code.encoding.stabilizers, code.encoding.logical_z):
                    assert self._sim.peek_observable_expectation(stim.PauliString(signed)) == 1
            return super().measure(wire)

    qpu = BranchQPU(n + 1)
    registry = CallbackRegistry()
    program = compile_qasm("""QSTACKQASM 0.1; include "qstack/cliffords.inc";
        qubit[1] q; bit[1] c; measure q[0] -> c[0];""")
    step = lower_surface_code(program, registry, distance=3)
    machine = Machine(num_qubits=n + 1, registry=registry, qpu=qpu)
    for x in product((0, 1), repeat=checks):
        qpu.branch, qpu.peeked = iter(x), False
        assert machine.single_shot(step) == [0]
        assert qpu.peeked


def test_prepare_one_with_t_injection_and_recursive_calls():
    step = prepare_one_example()
    registry = CallbackRegistry()
    registry.selector("repeat_until_one")(lambda bits: "0" if bits[0] else "1")
    scheduled = inject_syndrome_extraction(lower_t_injection(step, registry))
    encoded = lower_surface_code(scheduled, registry, distance=3)
    atoms = lower_cliffords_to_atoms(encoded)
    assert not any(op.name.startswith(("qec.", "magic.", "cliffords.")) for op in atoms.module.walk())


def test_repeated_check_fixups_reuse_their_rule_and_give_the_same_witness(monkeypatch):
    source = inject_syndrome_extraction(bell("Z"))
    extracted = []
    extract = builder.extract_pattern

    def counted(*args, **kwargs):
        extracted.append(1)
        return extract(*args, **kwargs)

    monkeypatch.setattr(builder, "extract_pattern", counted)
    steps = {}
    for check in (True, False):
        monkeypatch.setattr(builder, "CHECK_REUSED_RULES", check)
        extracted.clear()
        steps[check] = (lower_surface_code(source, CallbackRegistry(), distance=3), len(extracted))
    (derived, every), (reused, fewer) = steps[True], steps[False]
    assert fewer < every
    assert reused.read_artifact().fingerprint() == derived.read_artifact().fingerprint()


def test_the_verifier_extracts_a_site_only_when_its_form_is_new(monkeypatch):
    step = lower_surface_code(inject_syndrome_extraction(bell("Z")), CallbackRegistry(), distance=3)
    extracted = []
    extract = witness_check.extract_pattern

    def counted(*args, **kwargs):
        extracted.append(1)
        return extract(*args, **kwargs)

    monkeypatch.setattr(witness_check, "extract_pattern", counted)
    reports = {}
    for check in (True, False):
        monkeypatch.setattr(witness_check, "CHECK_REFERENCES", check)
        extracted.clear()
        reports[check] = (_check_step(step, cache=False), len(extracted))
    (every, all_sites), (fewer, some_sites) = reports[True], reports[False]
    assert some_sites < all_sites
    assert (fewer.status, fewer.rules) == (every.status, every.rules)


def test_a_claim_unlike_its_rules_reference_site_is_still_refuted(monkeypatch):
    monkeypatch.setattr(witness_check, "CHECK_REFERENCES", False)
    step = lower_surface_code(inject_syndrome_extraction(bell("Z")), CallbackRegistry(), distance=3)
    witness = step.witness
    by_source = {tuple(op.name for op in rule.source.operations): rule.id for rule in witness.rules}
    round_, h = by_source[("qec.syndrome_extraction",)], by_source[("cliffords.h",)]
    claims = list(witness.claims)
    # A later claim of a round, renamed as the H rule, whose reference site comes first.
    first = next(index for index, claim in enumerate(claims) if claim.rule == h)
    later = next(index for index, claim in enumerate(claims) if claim.rule == round_ and index > first)
    claims[later] = replace(claims[later], rule=h)
    forged = CompilationResult.from_step(step.source, step.module, replace(witness, claims=tuple(claims)))
    report = _check_step(forged, cache=False)
    assert report.status == "REFUTED" and "does not instantiate rule" in report.detail
