"""Circuits with the layer structure of the QUOPS benchmark, through the surface code to atoms gates.

Thesis: Sections "Beyond testing" and "Cost" (Chapter 10).  QUOPS (Proctor et
al., arXiv:2609.12146) builds each layer from CNOTs on a uniformly random
pairing of the qubits, leaving one out at odd width, followed by a rotation
about a random Pauli axis by a random angle on each qubit.  Here each rotation
is replaced by T, S, X, Y or Z, chosen at random, so that the circuit is exact
in Clifford+T; there are no mirror circuits.  The circuits are compiled
through T-injection, syndrome-extraction scheduling and the surface code,
which encodes each magic state with an encoder kernel, to atoms gates, every
step checked.  They are not run:
their T gates rule out stabilizer simulation, and their qubits are too many for
a state vector.

    python benchmarks/quops.py --widths 4 8 --layers 4 --distances 3 [--seed 7] [--warm] [--csv out.csv]

Every combination of width, layers and distance is compiled, each with an
empty verdict cache and, with ``--warm``, again with the verdicts the first
run left.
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
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm

COLUMNS = ("width", "layers", "distance", "t_gates", "physical_data_qubits", "atom_gates", *FIELDS)


def quops_like(width: int, layers: int, seed: int) -> tuple[str, int]:
    """The program's QSTACKQASM and its number of T gates."""
    rng = Random(seed)
    lines = [
        "QSTACKQASM 0.1;",
        'include "qstack/cliffords.inc";',
        'include "qstack/magic.inc";',
        f"qubit[{width}] q;",
        f"bit[{width}] out;",
    ]
    t_gates = 0
    for _ in range(layers):
        wires = list(range(width))
        rng.shuffle(wires)
        lines.extend(f"cx q[{control}], q[{target}];" for control, target in zip(wires[::2], wires[1::2]))
        for qubit in range(width):
            gate = rng.choice(("t", "s", "x", "y", "z"))
            t_gates += gate == "t"
            lines.append(f"{gate} q[{qubit}];")
    lines.extend(f"measure q[{qubit}] -> out[{qubit}];" for qubit in range(width))
    return "\n".join(lines), t_gates


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--widths", type=int, nargs="+", default=[4])
    parser.add_argument("--layers", type=int, nargs="+", default=[4])
    parser.add_argument("--distances", type=int, nargs="+", default=[3])
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--warm", action="store_true", help="compile each program again with the verdicts cached")
    parser.add_argument("--csv", help="also write the rows to this file")
    args = parser.parse_args()

    rows = []
    for width, layers, distance in itertools.product(args.widths, args.layers, args.distances):
        source, t_gates = quops_like(width, layers, args.seed)
        registry = CallbackRegistry()

        def compile_steps():
            injected = lower_t_injection(compile_qasm(source), registry)
            scheduled = inject_syndrome_extraction(injected)
            encoded = lower_surface_code(scheduled, registry, distance=distance)
            return [injected, scheduled, encoded, lower_cliffords_to_atoms(encoded)]

        steps, measured = measure(compile_steps, warm=args.warm)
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
