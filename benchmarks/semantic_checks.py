"""Semantic checks and classical obligations of each step, for the programs of the evaluation.

Thesis: Chapter 9.  A rule needs a semantic check if a rule verifier decides
it; the checker decides the others itself, by comparing structure.  For each
step the script prints its claims, its rules, how many of those rules needed a
semantic check, and the callbacks it leaves as classical obligations; for each
program, the totals.  It compiles ``prepare_one`` through the Steane code and
the surface code, and the GHZ states, the QUOPS mirror circuits and the
order-finding programs of ``ghz.py``, ``quops.py`` and ``shor.py`` at the sizes
the thesis reports, except order finding for N = 3233, whose counts are in the
rows of ``shor.py``.

    python benchmarks/semantic_checks.py [prepare_one] [ghz] [quops] [shor]
"""

import argparse
import itertools

import across_layers
import shor
from quops import quops_mirror
from support import ghz, measure, prepare_one_registry

from qstack.passes import (
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_steane,
    lower_surface_code,
    lower_t_injection,
)
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_syrup

GHZ_SIZES = [(distance, patches) for distance in (3, 5, 7) for patches in (2, 4, 8, 16)]
QUOPS_SIZES = [(4, 4, 3), (8, 4, 3), (16, 4, 3), (32, 4, 3), (8, 8, 3), (8, 16, 3), (8, 32, 3), (4, 4, 5), (4, 4, 7)]
SHOR_PROGRAMS = [(15, 2, True), (21, 2, False)]


def prepare_one(encode):
    registry = prepare_one_registry()
    steps = across_layers.to_clifford_t(registry)
    encoded = encode(steps[-1], registry)
    return [*steps, encoded, lower_cliffords_to_atoms(encoded)]


def ghz_steps(distance, patches):
    scheduled = inject_syndrome_extraction(ghz(patches))
    encoded = lower_surface_code(scheduled, CallbackRegistry(), distance=distance)
    return [scheduled, encoded, lower_cliffords_to_atoms(encoded)]


def quops_steps(width, layers, distance):
    registry = CallbackRegistry()
    injected = lower_t_injection(compile_syrup(quops_mirror(width, layers, seed=7)[0]), registry)
    scheduled = inject_syndrome_extraction(injected)
    encoded = lower_surface_code(scheduled, registry, distance=distance)
    return [injected, scheduled, encoded, lower_cliffords_to_atoms(encoded)]


def show(name, compile_steps):
    steps, rows = measure(compile_steps)
    print(name)
    totals = [0, 0, 0, 0]
    for step, row in zip(steps, rows, strict=True):
        semantic = sum(item.backend != "structural" for item in step.report.rules)
        callbacks = sorted({item.symbol for rule in step.report.rules for item in rule.obligations})
        counts = (row["claims"], row["rules"], semantic, len(callbacks))
        totals = [total + count for total, count in zip(totals, counts)]
        print(f"  {row['pass']:36} claims={counts[0]:<6} rules={counts[1]:<4} semantic={counts[2]:<3} {callbacks}")
    print("  total: claims={} rules={} semantic={} obligations={}".format(*totals), flush=True)


PROGRAMS = ("prepare_one", "ghz", "quops", "shor")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("programs", nargs="*", help=f"any of {', '.join(PROGRAMS)}; all by default")
    programs = parser.parse_args().programs or PROGRAMS
    if unknown := set(programs) - set(PROGRAMS):
        parser.error(f"unknown programs: {', '.join(sorted(unknown))}")
    if "prepare_one" in programs:
        show("prepare_one, Steane", lambda: prepare_one(lower_steane))
        show("prepare_one, surface code d=3", lambda: prepare_one(lambda *args: lower_surface_code(*args, distance=3)))
    if "ghz" in programs:
        for distance, patches in GHZ_SIZES:
            show(f"ghz distance={distance} patches={patches}", lambda: ghz_steps(distance, patches))
    if "quops" in programs:
        for size in QUOPS_SIZES:
            show("quops width={} layers={} distance={}".format(*size), lambda: quops_steps(*size))
    if "shor" in programs:
        for (modulus, base, small), code in itertools.product(SHOR_PROGRAMS, ("steane", "surface")):
            source = shor.build(modulus, base, small=small)[0]
            show(f"shor N={modulus} a={base} {code}", lambda: shor.compile_steps(source, code, shor.registry()))


if __name__ == "__main__":
    main()
