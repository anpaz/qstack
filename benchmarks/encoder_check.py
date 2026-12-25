"""How long Pauliverse takes to check the encoder kernel of the surface code at growing distance.

Thesis: Section "Checking a step" (Chapter 9), on how magic states are built.
A program with one T gate goes through T-injection and the surface code, which
prepares the magic state on one qubit and calls an encoder kernel it adds.
For each distance, the script projects the step's encoder rule as the checker
does and asks Pauliverse to check it, five times, and prints the kernel's
qubits and gates and the median time of the backend's check.

    python benchmarks/encoder_check.py [--distances 3 5 7 9]
"""

import argparse
import logging
import statistics
import time

from qstack.compilation import parse_module
from qstack.passes import lower_surface_code, lower_t_injection
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm
from qstack.verification import installed_rule_backends
from qstack.verification.rules import check_structural_rule

ONE_T = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--distances", type=int, nargs="+", default=[3, 5, 7, 9])
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    (pauliverse,) = (backend for backend in installed_rule_backends() if backend.name == "pauliverse")
    print(f"{'d':>3} {'qubits':>7} {'gates':>6} {'median (ms)':>12}  verdict")
    for distance in args.distances:
        registry = CallbackRegistry()
        step = lower_surface_code(lower_t_injection(compile_qasm(ONE_T), registry), registry, distance=distance)
        (rule,) = (rule for rule in step.witness.rules if rule.kind == "encoder")
        source = parse_module(step.artifact.source)
        projected = check_structural_rule(rule, source, step.module, step.witness.encoding)
        times = []
        for _ in range(args.repeats):
            start = time.perf_counter()
            verdict = pauliverse.check(projected)
            times.append(time.perf_counter() - start)
        gates = len(projected.target.operations)
        print(
            f"{distance:3} {projected.target.width:7} {gates:6} {statistics.median(times) * 1000:12.1f}  "
            f"{verdict.status}: {verdict.detail}"
        )


if __name__ == "__main__":
    main()
