"""Programs compiled across layers, every step checked: the numbers of Section "Verified compilation across layers".

Thesis: Chapter 10.  Three pipelines, each with an empty verdict cache:

- ``steane``: ``prepare_one`` from ``toy`` gates through T-injection and the
  Steane code to ``atoms`` gates and, from the same encoded program, to ``h2``
  gates; both programs are run.
- ``surface``: the same program through the surface code at distance 3 to
  ``atoms`` gates.  It needs 27 qubits, two patches and a check ancilla, and
  its T gates rule out Stim.  With ``--surface-minutes M``, the script tries
  one shot in the state-vector simulator and stops it after M minutes.
- ``stack``: a program with H and S, with syndrome extraction scheduled,
  through the Steane code twice: the concatenated Steane code, 49 qubits per
  logical qubit.  It is run in Stim.
- ``repetition``: a program that prepares a one, through the bit-flip and then
  the phase-flip repetition code.  In this order the two give the nine-qubit
  phase-flip repetition code; Shor's code needs the other order, which the
  bit-flip pass's H rule stops (``rep3_defect.py``).  It is run.

For each step the script prints its verdict, rules, claims and times; for the
last step of each target, its claims and rules by kind and the backends that
decided them, its gate count, and the outcomes of a few shots.

    python benchmarks/across_layers.py [steane] [surface] [stack] [repetition] [--shots N] [--surface-minutes M]
"""

import argparse
import signal
import time
from collections import Counter

from support import PREPARE_ONE, measure, prepare_one_registry

from qstack.passes import (
    InlineCalls,
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_cliffords_to_h2,
    lower_steane,
    lower_surface_code,
    lower_t_injection,
    lower_toy_to_clifford_t,
    optimize_cliffords,
)
from qstack.passes.rep3_bit import lower_rep3_bit
from qstack.passes.rep3_phase import lower_rep3_phase
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm

HSSH = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
h q[0]; s q[0]; s q[0]; h q[0]; measure q[0] -> c[0];"""
"""S S is Z and H Z H is X, so the program measures 1."""

ONE = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
x q[0]; measure q[0] -> c[0];"""


def to_clifford_t(registry):
    """``prepare_one`` lowered to Clifford+T, inlined, optimized, T-injected and scheduled."""
    step = lower_toy_to_clifford_t(compile_qasm(PREPARE_ONE))
    inlined = InlineCalls({"rotate"}).run(step)
    optimized = optimize_cliffords(inlined)
    injected = lower_t_injection(optimized, registry)
    return [step, inlined, optimized, injected, inject_syndrome_extraction(injected)]


def summarize(step, prefix):
    """Print a step's claims and rules by kind, the backends that decided them, and its gate count."""
    kinds = {rule.id: rule.kind for rule in step.witness.rules}
    claims = Counter(kinds[claim.rule] for claim in step.witness.claims)
    rules = Counter(kinds.values())
    backends = {}
    for item in step.report.rules:
        backends.setdefault(kinds[item.rule], Counter())[item.backend] += 1
    print(f"  {step.status}; {len(step.witness.claims)} claims, {len(kinds)} rules")
    for kind, count in claims.most_common():
        print(f"    {kind:12} {count:5} claims {rules[kind]:3} rules  {dict(backends[kind])}")
    gates = sum(op.name.startswith(prefix) for op in step.module.walk())
    print(f"  {gates} {prefix} gates")


def run(step, registry, qubits, shots, qpu=None):
    machine = Machine(num_qubits=qubits, registry=registry, **({"qpu": qpu} if qpu else {}))
    histogram = machine.eval(step, shots=shots).histogram()
    print(f"  outcomes in {shots} shots on {qubits} qubits: {dict(Counter(histogram))}")


def show(rows):
    for row in rows:
        print(
            f"  {row['pass']:36} {row['status']:40} rules={row['rules']:<4} claims={row['claims']:<6}"
            f" compile={row['compile_s']:<7} check={row['check_s']}"
        )


def steane(shots):
    registry = prepare_one_registry()

    def compile_steps():
        steps = to_clifford_t(registry)
        encoded = lower_steane(steps[-1], registry)
        return [*steps, encoded, lower_cliffords_to_atoms(encoded), lower_cliffords_to_h2(encoded)]

    steps, rows = measure(compile_steps)
    show(rows)
    for step, prefix in ((steps[-2], "atoms."), (steps[-1], "h2.")):
        print(f"last step to {prefix[:-1]}:")
        summarize(step, prefix)
        run(step, registry, 15, shots)


class _OutOfTime(Exception):
    pass


def _out_of_time(_signum, _frame):
    raise _OutOfTime


def surface(_shots, minutes=None):
    registry = prepare_one_registry()

    def compile_steps():
        steps = to_clifford_t(registry)
        encoded = lower_surface_code(steps[-1], registry, distance=3)
        return [*steps, encoded, lower_cliffords_to_atoms(encoded)]

    steps, rows = measure(compile_steps)
    show(rows)
    print("last step to atoms:")
    summarize(steps[-1], "atoms.")
    if minutes:
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.alarm(int(minutes * 60))
        start = time.monotonic()
        try:
            outcome = Machine(num_qubits=27, registry=registry).single_shot(steps[-1])
            print(f"  one shot on 27 qubits in {time.monotonic() - start:.0f} s: {outcome}")
        except _OutOfTime:
            print(f"  one shot on 27 qubits did not finish within {minutes} minutes")
        finally:
            signal.alarm(0)


def stack(shots):
    registry = CallbackRegistry()

    def compile_steps():
        scheduled = inject_syndrome_extraction(compile_qasm(HSSH))
        outer = lower_steane(scheduled, registry)
        return [scheduled, outer, lower_steane(outer, registry)]

    steps, rows = measure(compile_steps)
    show(rows)
    print("last step:")
    summarize(steps[-1], "cliffords.")
    run(steps[-1], registry, 56, shots, qpu="stim")


def repetition(shots):
    registry = CallbackRegistry()

    def compile_steps():
        bit = lower_rep3_bit(compile_qasm(ONE), registry)
        return [bit, lower_rep3_phase(bit, registry)]

    steps, rows = measure(compile_steps)
    show(rows)
    print("last step:")
    summarize(steps[-1], "cliffords.")
    run(steps[-1], registry, 9, shots)


PIPELINES = {"steane": steane, "surface": surface, "stack": stack, "repetition": repetition}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("pipelines", nargs="*", help=f"any of {', '.join(PIPELINES)}; all by default")
    parser.add_argument("--shots", type=int, default=10)
    parser.add_argument("--surface-minutes", type=float, help="try one shot of the surface-code program for this long")
    args = parser.parse_args()
    for name in args.pipelines or PIPELINES:
        print(name)
        if name == "surface":
            surface(args.shots, args.surface_minutes)
        else:
            PIPELINES[name](args.shots)


if __name__ == "__main__":
    main()
