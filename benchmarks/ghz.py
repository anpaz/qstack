"""GHZ states through the surface code to atoms gates, at growing distance and number of patches.

Thesis: Section "Scale" (Chapter 10), and the cost measurements of Section
"Cost".  Each qubit of the program becomes one surface-code patch, and the
CNOTs between patches are transversal.  Each size is compiled with an empty
verdict cache and, with ``--warm``, again with the verdicts the first run left.
For each step the script prints its verdict, rules, claims and the seconds to
compile and to check it.  With ``--shots``, it runs the program in Stim and
checks that every outcome is all zeros or all ones.

    python benchmarks/ghz.py --distances 3 5 7 --patches 2 4 8 16 [--warm] [--shots 16] [--csv out.csv]
"""

import argparse

from support import FIELDS, ghz, measure, write_csv

from qstack.passes import SurfaceCodeLowering, inject_syndrome_extraction, lower_cliffords_to_atoms, lower_surface_code
from qstack.runtime import CallbackRegistry, Machine

COLUMNS = ("distance", "patches", "qubits", "atom_gates", *FIELDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--distances", type=int, nargs="+", default=[3, 5])
    parser.add_argument("--patches", type=int, nargs="+", default=[2, 4])
    parser.add_argument("--warm", action="store_true", help="compile each size again with the verdicts cached")
    parser.add_argument("--shots", type=int, default=0)
    parser.add_argument("--csv", help="also write the rows to this file")
    args = parser.parse_args()

    rows = []
    for distance in args.distances:
        physical = SurfaceCodeLowering(distance).encoding.physical_qubits
        for patches in args.patches:
            registry = CallbackRegistry()

            def compile_steps():
                scheduled = inject_syndrome_extraction(ghz(patches))
                encoded = lower_surface_code(scheduled, registry, distance=distance)
                return [scheduled, encoded, lower_cliffords_to_atoms(encoded)]

            steps, measured = measure(compile_steps, warm=args.warm)
            atoms = steps[-1]
            # Every patch, and one check ancilla at a time.
            qubits = patches * physical + 1
            atom_gates = sum(op.name.startswith("atoms.") for op in atoms.module.walk())
            for row in measured:
                row = dict(distance=distance, patches=patches, qubits=qubits, atom_gates=atom_gates, **row)
                rows.append(row)
                print(" ".join(f"{key}={row[key]}" for key in COLUMNS), flush=True)
            if args.shots:
                machine = Machine(num_qubits=qubits, registry=registry, qpu="stim")
                outcomes = dict(machine.eval(atoms, shots=args.shots).histogram())
                assert all(len(set(outcome)) == 1 for outcome in outcomes), outcomes
                print(f"  outcomes in {args.shots} shots:", {"".join(map(str, k)): v for k, v in outcomes.items()})
    if args.csv:
        write_csv(args.csv, COLUMNS, rows)


if __name__ == "__main__":
    main()
