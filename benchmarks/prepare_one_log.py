"""The step log of prepare_one from toy gates through the Steane code to atoms gates, with no cached verdicts.

Thesis: Table "tab:impl-log" (Chapter 8).  Prints one row per step: the pass,
its verdict, its number of rules, and the seconds it took to compile and to
check the step.  Times vary from machine to machine and run to run.

    python benchmarks/prepare_one_log.py
"""

from support import PREPARE_ONE, StepLog, cold_cache, prepare_one_registry

from qstack.passes import (
    InlineCalls,
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_steane,
    lower_t_injection,
    lower_toy_to_clifford_t,
    optimize_cliffords,
)
from qstack.surface import compile_syrup


def main():
    registry = prepare_one_registry()
    with cold_cache(), StepLog() as log:
        step = lower_toy_to_clifford_t(compile_syrup(PREPARE_ONE))
        step = optimize_cliffords(InlineCalls({"rotate"}).run(step))
        step = inject_syndrome_extraction(lower_t_injection(step, registry))
        step = lower_cliffords_to_atoms(lower_steane(step, registry))
    print(f"{'pass':36} {'verdict':40} {'rules':>5} {'compile (s)':>12} {'check (s)':>10}")
    for line in log.steps:
        print(
            f"{line.pass_id:36} {line.status:40} {line.rules:5} {line.compile_seconds:12.2f} {line.check_seconds:10.2f}"
        )
    print("final status:", step.status)


if __name__ == "__main__":
    main()
