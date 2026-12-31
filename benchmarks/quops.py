"""Mirror circuits of the QUOPS benchmark, through the surface code to atoms gates.

Thesis: Sections "Mirror circuits from QUOPS" and "Cost" (Chapter 9).  QUOPS
(Proctor et al., arXiv:2609.12146) builds each layer from CNOTs on a uniformly
random pairing of the qubits, leaving one out at odd width, followed by a
rotation about a random Pauli axis by a random angle on each qubit.  It
estimates how well a machine runs such a circuit C from mirror circuits: a
random single-qubit Clifford on each qubit, C, the inverse of C, and the
inverse Cliffords, each followed by a random Pauli.  Without noise a mirror
circuit always returns the same bits, which this script computes.

As in the paper's experiments on logical qubits, angles are multiples of pi/4,
so the circuits are exact in Clifford+T.  The benchmark's other randomizations,
Pauli twirling and the Paulis that account for synthesis error, only serve to
characterize noise and are left out.  The random choices are made once per
program, where the benchmark can make them again on every shot.

The circuits are compiled through T-injection, syndrome-extraction scheduling
and the surface code, which encodes each magic state with an encoder kernel,
to atoms gates, every step checked.  The compiled circuits are not run: their T
gates rule out stabilizer simulation, and their qubits are too many for a state
vector.  With ``--source-shots``, the source circuits of at most ten qubits are
run in the state-vector simulator, and must return the predicted bits.

    python benchmarks/quops.py --widths 4 8 --layers 4 --distances 3 [--seed 7] [--warm] [--source-shots 20] [--csv out.csv]

Every combination of width, layers and distance is compiled, each with an
empty verdict cache and, with ``--warm``, again with the verdicts the first
run left.  Layers are those of C; the mirror circuit has twice as many.
"""

import argparse
import itertools
from random import Random

from support import FIELDS, measure, write_csv

from qstack.passes import (
    SurfaceCodeLowering,
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_surface_code,
    lower_t_injection,
)
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_syrup

COLUMNS = ("width", "layers", "distance", "t_gates", "physical_data_qubits", "atom_gates", *FIELDS)


# Rz(k pi/4) in Clifford+T, up to a global phase, for k = 0 to 7.
_RZ = ((), ("t",), ("s",), ("s", "t"), ("z",), ("z", "t"), ("z", "s"), ("z", "s", "t"))

# The gates before and after Rz that turn it into a rotation about each axis.  S and then Z is the inverse of S.
_AXES = {"x": (("h",), ("h",)), "y": (("s", "z", "h"), ("h", "s")), "z": ((), ())}

# The six Cliffords that, times a Pauli, give the 24 single-qubit Cliffords: I, H, S, HS, SH and HSH, with their inverses.
_FRAMES = (
    ((), ()),
    (("h",), ("h",)),
    (("s",), ("s", "z")),
    (("s", "h"), ("h", "s", "z")),
    (("h", "s"), ("s", "z", "h")),
    (("h", "s", "h"), ("h", "s", "z", "h")),
)

_PAULIS = ((), ("x",), ("y",), ("z",))


def _rotation(axis: str, k: int) -> tuple[str, ...]:
    """The rotation by ``k pi/4`` about a Pauli axis, up to a global phase."""
    k %= 8
    if k == 0:
        return ()
    if k == 4:
        return (axis,)
    before, after = _AXES[axis]
    return (*before, *_RZ[k], *after)


def quops_mirror(width: int, layers: int, seed: int) -> tuple[str, int, tuple[int, ...]]:
    """A mirror circuit's Syrup, its number of T gates, and the bits it returns without noise."""
    rng = Random(seed)
    circuit = []
    for _ in range(layers):
        wires = list(range(width))
        rng.shuffle(wires)
        pairs = list(zip(wires[::2], wires[1::2]))
        rotations = [(rng.choice("xyz"), rng.randrange(8)) for _ in range(width)]
        circuit.append((pairs, rotations))
    frames = [rng.choice(_FRAMES) for _ in range(width)]
    first = [rng.choice(_PAULIS) for _ in range(width)]
    last = [rng.choice(_PAULIS) for _ in range(width)]

    gates = []

    def apply(names, qubit):
        gates.extend(f"{name} q[{qubit}];" for name in names)

    for qubit in range(width):
        apply((*first[qubit], *frames[qubit][0]), qubit)
    for pairs, rotations in circuit:
        gates.extend(f"cx q[{control}], q[{target}];" for control, target in pairs)
        for qubit, (axis, k) in enumerate(rotations):
            apply(_rotation(axis, k), qubit)
    for pairs, rotations in reversed(circuit):
        for qubit, (axis, k) in enumerate(rotations):
            apply(_rotation(axis, -k), qubit)
        gates.extend(f"cx q[{control}], q[{target}];" for control, target in pairs)
    for qubit in range(width):
        apply((*frames[qubit][1], *last[qubit]), qubit)

    # What is left on each qubit is the product of its two Paulis; X and Y flip the bit.
    outcome = tuple(sum(pauli in (("x",), ("y",)) for pauli in paulis) % 2 for paulis in zip(first, last))
    lines = [
        "syrup 0.1;",
        'include "qstack/cliffords.inc";',
        'include "qstack/magic.inc";',
        f"qubit[{width}] q;",
        f"bit[{width}] out;",
        *gates,
        *(f"measure q[{qubit}] -> out[{qubit}];" for qubit in range(width)),
    ]
    return "\n".join(lines), sum(gate.startswith("t ") for gate in gates), outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--widths", type=int, nargs="+", default=[4])
    parser.add_argument("--layers", type=int, nargs="+", default=[4])
    parser.add_argument("--distances", type=int, nargs="+", default=[3])
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--warm", action="store_true", help="compile each program again with the verdicts cached")
    parser.add_argument("--source-shots", type=int, default=0, help="run each source of at most ten qubits")
    parser.add_argument("--csv", help="also write the rows to this file")
    args = parser.parse_args()

    rows = []
    for width, layers, distance in itertools.product(args.widths, args.layers, args.distances):
        source, t_gates, outcome = quops_mirror(width, layers, args.seed)
        registry = CallbackRegistry()

        def compile_steps():
            injected = lower_t_injection(compile_syrup(source), registry)
            scheduled = inject_syndrome_extraction(injected)
            encoded = lower_surface_code(scheduled, registry, distance=distance)
            return [injected, scheduled, encoded, lower_cliffords_to_atoms(encoded)]

        steps, measured = measure(compile_steps, warm=args.warm)
        if args.source_shots and width <= 10:
            outcomes = dict(Machine(num_qubits=width).eval(compile_syrup(source), shots=args.source_shots).histogram())
            assert set(outcomes) == {outcome}, (outcomes, outcome)
            print(f"  source returned {outcome} in {args.source_shots} shots", flush=True)
        atoms = steps[-1]
        names = [op.name for op in atoms.module.walk()]
        assert not any(name.startswith(("cliffords.", "magic.", "qec.")) for name in names)
        sizes = dict(
            width=width,
            layers=layers,
            distance=distance,
            t_gates=t_gates,
            physical_data_qubits=width * SurfaceCodeLowering(distance).encoding.physical_qubits,
            atom_gates=sum(name.startswith("atoms.") for name in names),
        )
        for row in measured:
            row = {**sizes, **row}
            rows.append(row)
            print(" ".join(f"{key}={row[key]}" for key in COLUMNS), flush=True)
    if args.csv:
        write_csv(args.csv, COLUMNS, rows)


if __name__ == "__main__":
    main()
