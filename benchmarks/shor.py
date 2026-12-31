"""The quantum part of Shor's algorithm, order finding, through a code to atoms gates.

Thesis: Section "Order finding" (Chapter 9).  The program finds the order r of
a modulo N, the smallest r with a^r = 1 mod N, by phase estimation on the
operator that multiplies by a modulo N.  It is written in Syrup with Clifford
gates, T and the Toffoli gate ``ccx``, and ``examples/10.shor.ipynb`` builds
it with the same functions:

- Modular exponentiation applies, for each bit of the exponent, a controlled
  multiplication by a^(2^i) mod N.  The general construction multiplies out of
  place with controlled modular adders built from ripple-carry adders
  (Beauregard; Cuccaro et al.).  For N = 15 and a = 2, ``--small`` uses the
  circuit of the IBM tutorial instead, where multiplying by 2 or 4 permutes
  the bits.
- The inverse quantum Fourier transform is semiclassical (Griffiths and Niu):
  one control qubit is prepared, used and measured for each bit of the phase,
  and a selector chooses the phase correction for the next bit from the bits
  measured so far.  Only the two largest corrections are kept, so each is S
  dagger, T dagger or both (Coppersmith's approximate QFT).  When r is a power
  of two, as for N = 15, the transform is exact.

    python benchmarks/shor.py 15 2 --small --shots 200 --codes steane surface
    python benchmarks/shor.py 21 2 --check-arithmetic --codes steane surface [--warm] [--csv out.csv]
    python benchmarks/shor.py 3233 3 --check-arithmetic --codes steane

With ``--shots``, the source runs in the state-vector simulator, and the
script reports the phases measured and the orders they give.  With
``--check-arithmetic``, it runs each distinct controlled multiplication of the
general construction on every basis state, as a classical reversible circuit.  With
``--codes``, it compiles the program through Toffoli lowering, T-injection,
syndrome-extraction scheduling and each code to atoms gates, every step
checked, without running the result.
"""

from __future__ import annotations

import argparse
import itertools
import re
import time
from collections import Counter
from fractions import Fraction
from math import gcd

from support import FIELDS, measure, write_csv

from qstack.passes import (
    inject_syndrome_extraction,
    lower_cliffords_to_atoms,
    lower_steane,
    lower_surface_code,
    lower_t_injection,
    lower_ccx_to_clifford_t,
)
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_syrup

COLUMNS = ("modulus", "base", "form", "code", "distance", "qubits", "toffolis", "atom_gates", *FIELDS, "semantic")

HEADER = """syrup 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
extern correct_one(bit) -> int;
extern correct_two(bit, bit) -> int;"""


def define(name, params, body):
    """A Syrup ``def`` with these qubit parameters and statements."""
    lines = "".join(f"  {statement}\n" for statement in body)
    return f"def {name}({', '.join('qubit ' + p for p in params)}) {{\n{lines}}}"


def order_finding(modulus, base, multiplication):
    """The Syrup program that estimates the phase of multiplying by base modulo modulus.

    ``multiplication`` is a pair: the text of the ``def``s that multiply, and
    the names of the ancillas they need.  ``timesK(c, x0, ..., ancillas)``
    multiplies the work register x by K if the control c is 1.

    Each bit is copied onto one or two ancillas before it is measured, since a
    bit is read only once: the copies feed the next two selectors, and the
    control's own bit is returned.
    """
    definitions, ancillas = multiplication
    n = modulus.bit_length()
    bits = 2 * n
    work = [*(f"x{i}" for i in range(n)), *ancillas]
    lines = [HEADER, definitions, *(f"qubit {q};" for q in work), f"bit[{bits}] phase;", "x x0;"]
    for k in range(bits):
        c = f"c{k}"
        s_dg, t_dg = f"z {c}; s {c};", f"z {c}; s {c}; t {c};"
        lines.append(f"qubit {c}; h {c};")
        factor = pow(base, 2 ** (bits - 1 - k), modulus)
        if factor != 1:
            lines.append(f"times{factor}({c}, {', '.join(work)});")
        if k == 1:
            lines.append(f"switch (correct_one(p0)) {{ case 0 {{ }} case 1 {{ {s_dg} }} }}")
        elif k >= 2:
            lines.append(
                f"switch (correct_two(p{k - 1}, r{k - 2})) "
                f"{{ case 0 {{ }} case 1 {{ {s_dg} }} case 2 {{ {t_dg} }} case 3 {{ {s_dg} {t_dg} }} }}"
            )
        lines.append(f"h {c};")
        if k < bits - 1:
            lines.append(f"qubit d{k}; bit p{k}; cx {c}, d{k}; measure d{k} -> p{k};")
        if k < bits - 2:
            lines.append(f"qubit e{k}; bit r{k}; cx {c}, e{k}; measure e{k} -> r{k};")
        lines.append(f"measure {c} -> phase[{k}];")
    lines += [f"bit w_{q}; measure {q} -> w_{q};" for q in work]
    return "\n".join(lines)


def rotations_15():
    """Controlled multiplication by 2 and by 4 modulo 15, which rotate the bits of x.  No ancillas."""
    definitions = """def cswap(qubit c, qubit a, qubit b) {
  cx b, a;
  ccx c, a, b;
  cx b, a;
}
def times2(qubit c, qubit x0, qubit x1, qubit x2, qubit x3) {
  cswap(c, x2, x3);
  cswap(c, x1, x2);
  cswap(c, x0, x1);
}
def times4(qubit c, qubit x0, qubit x1, qubit x2, qubit x3) {
  cswap(c, x0, x2);
  cswap(c, x1, x3);
}"""
    return definitions, []


def modular_multiplication(modulus, base):
    """The ``def``s that multiply by base^(2^i) mod N for i < 2n, and the ancillas they need.

    The ancillas are u (the control AND a bit of x), t (a constant, n bits),
    b (the accumulator, n + 1 bits), k (the adder's carry) and f (the modular
    adder's flag).  They start at 0, and every multiplication returns them to 0.
    """
    n = modulus.bit_length()
    x = [f"x{i}" for i in range(n)]
    t = [f"t{i}" for i in range(n)]
    b = [f"b{i}" for i in range(n + 1)]
    adder = [*t, *b, "k"]
    work = [*t, *b, "k", "f"]
    add, sub = f"add({', '.join(adder)});", f"sub({', '.join(adder)});"
    definitions = {}

    # One def holds the only ccx, so that it is compiled once and every use is a call.
    definitions["toffoli"] = define("toffoli", ["a", "b", "c"], ["ccx a, b, c;"])

    # b += t, with the carry out into b[n] (Cuccaro et al.), and b -= t as ~(~b + t).
    definitions["maj"] = define("maj", ["c", "b", "a"], ["cx a, b;", "cx a, c;", "toffoli(c, b, a);"])
    definitions["uma"] = define("uma", ["c", "b", "a"], ["toffoli(c, b, a);", "cx a, c;", "cx c, b;"])
    carries = ["k", *t[:-1]]
    definitions["add"] = define(
        "add",
        adder,
        [
            *(f"maj({carries[i]}, {b[i]}, {t[i]});" for i in range(n)),
            f"cx {t[-1]}, {b[n]};",
            *(f"uma({carries[i]}, {b[i]}, {t[i]});" for i in reversed(range(n))),
        ],
    )
    flip = [f"x {q};" for q in b]
    definitions["sub"] = define("sub", adder, [*flip, add, *flip])

    def load(constant, control=None):
        """Write a constant into t, or XOR it in if the control is 1; the same statements clear it."""
        return [f"cx {control}, {t[i]};" if control else f"x {t[i]};" for i in range(n) if constant >> i & 1]

    def modular_adder(constant):
        """b += constant mod N if u, for b < N (Beauregard)."""
        name = f"modadd{constant}"
        definitions[name] = define(
            name,
            ["u", *work],
            [
                *load(constant, "u"), add, *load(constant, "u"),  # b += constant
                *load(modulus), sub, *load(modulus),  # b -= N, negative if b[n] is 1
                f"cx {b[n]}, f;",
                *load(modulus, "f"), add, *load(modulus, "f"),  # add N back if negative
                *load(constant, "u"), sub, *load(constant, "u"),  # clear f: b - constant is negative
                f"x {b[n]};", f"cx {b[n]}, f;", f"x {b[n]};",  # exactly when N was not added back
                *load(constant, "u"), add, *load(constant, "u"),
            ],
        )  # fmt: skip
        return name

    def multiplier(factor):
        """x -> factor * x mod N if c: b += factor * x, swap x and b, b -= factor^-1 * x."""
        body = []
        for step, constant in enumerate((factor, modulus - pow(factor, -1, modulus))):
            if step:
                for i in range(n):
                    body += [f"cx {b[i]}, {x[i]};", f"toffoli(c, {x[i]}, {b[i]});", f"cx {b[i]}, {x[i]};"]
            for i in range(n):
                if shifted := (constant << i) % modulus:
                    adder_name = modular_adder(shifted)
                    body += [
                        f"toffoli(c, {x[i]}, u);",
                        f"{adder_name}(u, {', '.join(work)});",
                        f"toffoli(c, {x[i]}, u);",
                    ]
        definitions[f"times{factor}"] = define(f"times{factor}", ["c", *x, "u", *work], body)

    for factor in {pow(base, 2**i, modulus): None for i in range(2 * n)}:
        if factor != 1:
            multiplier(factor)
    return "\n".join(definitions.values()), ["u", *work]


def build(modulus, base, small=False):
    """The source, the work qubits, the number of phase bits, and the Toffoli gates of one run."""
    if small:
        assert (modulus, base) == (15, 2)
        multiplication = rotations_15()
    else:
        multiplication = modular_multiplication(modulus, base)
    definitions, ancillas = multiplication
    n = modulus.bit_length()
    kernels = parse_kernels(definitions)
    factors = [pow(base, 2**i, modulus) for i in range(2 * n)]
    toffolis = sum(count_toffolis(kernels, f"times{factor}") for factor in factors if factor != 1)
    work = [*(f"x{i}" for i in range(n)), *ancillas]
    return order_finding(modulus, base, multiplication), work, 2 * n, toffolis


def registry():
    """The selectors of the semiclassical transform: case 1 applies S dagger, 2 T dagger, 3 both."""
    callbacks = CallbackRegistry()
    callbacks.selector("correct_one")(lambda bits: str(bits[0]))
    callbacks.selector("correct_two")(lambda bits: str(bits[0] + 2 * bits[1]))
    return callbacks


def compile_steps(source, code, callbacks, distance=3):
    """The steps from the source through the Steane or the surface code to atoms gates."""
    lowered = lower_ccx_to_clifford_t(compile_syrup(source))
    injected = lower_t_injection(lowered, callbacks)
    scheduled = inject_syndrome_extraction(injected)
    if code == "steane":
        encoded = lower_steane(scheduled, callbacks)
    else:
        encoded = lower_surface_code(scheduled, callbacks, distance=distance)
    return [lowered, injected, scheduled, encoded, lower_cliffords_to_atoms(encoded)]


def parse_kernels(text):
    """The ``def``s of a source: name -> (parameters, statements), each statement a list of words."""
    kernels = {}
    for name, params, body in re.findall(r"def (\w+)\(([^)]*)\) \{\n(.*?)\n\}", text, re.S):
        statements = [re.findall(r"\w+", line) for line in body.split(";") if line.strip()]
        kernels[name] = ([p.split()[1] for p in params.split(",")], statements)
    return kernels


def count_toffolis(kernels, name):
    """The Toffoli gates that one call of a kernel applies."""
    statements = kernels[name][1]
    return sum(1 if s[0] == "ccx" else count_toffolis(kernels, s[0]) for s in statements if s[0] not in ("x", "cx"))


def run_classically(kernels, name, qubits, state, ones):
    """Apply a kernel of X, CX and Toffoli gates to many basis states at once.

    ``state`` maps each qubit to an integer whose bit j is the qubit's value in
    the j-th basis state, so one bitwise operation applies a gate to all of
    them.  ``ones`` has a 1 for every basis state.
    """
    params, statements = kernels[name]
    names = dict(zip(params, qubits, strict=True))
    for gate, *args in statements:
        wires = [names[a] for a in args]
        if gate == "x":
            state[wires[0]] ^= ones
        elif gate == "cx":
            state[wires[1]] ^= state[wires[0]]
        elif gate == "ccx":
            state[wires[2]] ^= state[wires[0]] & state[wires[1]]
        else:
            run_classically(kernels, gate, wires, state, ones)


def check_arithmetic(modulus, base):
    """Run each distinct controlled multiplication on every input: control 0 or 1, and x below the modulus.

    x must become factor * x mod N if the control is 1 and stay the same if it
    is 0, the control must not change, and the ancillas must return to 0.
    """
    definitions, ancillas = modular_multiplication(modulus, base)
    kernels = parse_kernels(definitions)
    n = modulus.bit_length()
    work = [*(f"x{i}" for i in range(n)), *ancillas]
    inputs = list(itertools.product((0, 1), range(modulus)))

    def pack(states):
        """The qubits' values in these (control, x) states, with every ancilla at 0."""
        packed = dict.fromkeys(["c", *work], 0)
        for j, (control, value) in enumerate(states):
            packed["c"] |= control << j
            for i in range(n):
                packed[f"x{i}"] |= (value >> i & 1) << j
        return packed

    factors = {pow(base, 2**i, modulus) for i in range(2 * n)} - {1}
    for factor in factors:
        state = pack(inputs)
        run_classically(kernels, f"times{factor}", ["c", *work], state, (1 << len(inputs)) - 1)
        assert state == pack([(c, x * factor % modulus if c else x) for c, x in inputs]), f"times{factor} is wrong"
    print(f"arithmetic: {len(factors)} distinct multiplications, right on all {len(inputs)} inputs", flush=True)


def order_from_phases(counts, bits, modulus, base):
    """The order that continued fractions give for each measured phase, None if it is not the order."""
    orders = Counter()
    for phase, count in counts.items():
        r = Fraction(phase, 1 << bits).limit_denominator(modulus).denominator
        orders[r if pow(base, r, modulus) == 1 else None] += count
    return orders


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("modulus", type=int)
    parser.add_argument("base", type=int)
    parser.add_argument("--small", action="store_true", help="the N = 15, a = 2 circuit of the IBM tutorial")
    parser.add_argument("--shots", type=int, default=0, help="run the source in the state-vector simulator")
    parser.add_argument("--check-arithmetic", action="store_true")
    parser.add_argument("--codes", nargs="*", default=[], choices=("steane", "surface"))
    parser.add_argument("--distance", type=int, default=3, help="the surface code's distance")
    parser.add_argument("--warm", action="store_true", help="compile again with the verdicts cached")
    parser.add_argument("--csv", help="also write the rows to this file")
    args = parser.parse_args()
    assert gcd(args.base, args.modulus) == 1

    source, work, bits, toffolis = build(args.modulus, args.base, small=args.small)
    qubits = len(work) + 3
    form = "small" if args.small else "general"
    print(
        f"N={args.modulus} a={args.base} {form}: {bits} phase bits, {qubits} qubits at once, "
        f"{toffolis} Toffolis per run, {len(source.splitlines())} lines of Syrup",
        flush=True,
    )
    if args.check_arithmetic:
        check_arithmetic(args.modulus, args.base)
    if args.shots:
        start = time.perf_counter()
        results = Machine(num_qubits=qubits, registry=registry()).eval(compile_syrup(source), shots=args.shots)
        counts = Counter()
        for outcome, count in dict(results.histogram()).items():
            counts[sum(bit << k for k, bit in enumerate(outcome[:bits]))] += count
        print(f"phases (out of 2^{bits}) in {args.shots} shots: {dict(sorted(counts.items()))}", flush=True)
        orders = order_from_phases(counts, bits, args.modulus, args.base)
        print(f"orders found: {dict(orders)}; {time.perf_counter() - start:.1f} s", flush=True)

    rows = []
    for code in args.codes:
        callbacks = registry()
        steps, measured = measure(lambda: compile_steps(source, code, callbacks, args.distance), warm=args.warm)
        names = [op.name for op in steps[-1].module.walk()]
        assert not any(name.startswith(("cliffords.", "magic.", "qec.")) for name in names)
        sizes = dict(
            modulus=args.modulus,
            base=args.base,
            form=form,
            code=code,
            distance=args.distance if code == "surface" else 3,
            qubits=qubits,
            toffolis=toffolis,
            atom_gates=sum(name.startswith("atoms.") for name in names),
        )
        # The rules of each step that a rule verifier decides; the checker decides the others.
        semantic = [sum(rule.backend != "structural" for rule in step.report.rules) for step in steps]
        for row, count in zip(measured, itertools.cycle(semantic)):
            row = {**sizes, **row, "semantic": count}
            rows.append(row)
            print(" ".join(f"{key}={row[key]}" for key in COLUMNS), flush=True)
    if args.csv:
        write_csv(args.csv, COLUMNS, rows)


if __name__ == "__main__":
    main()
