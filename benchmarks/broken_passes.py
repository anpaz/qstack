"""Passes broken on purpose, each in one place, and what the checker says about each.

Thesis: Section "The checker catches errors" (Chapter 9).  Each case changes
one thing in one pass, compiles a small program with it, and prints the step's
verdict and, for each refuted rule, its kind, the backend that refuted it and
its message.  Three cases also print the outcomes of the broken program
compiled with no backend: a test of them passes for ``steane-s`` and fails for
``t-correction-z`` and ``peephole-ss``.

- ``steane-s``: the Steane pass applies S to each qubit, which is S† on the code.
- ``peephole-ss``: the peephole optimizer removes ``s; s``, as it does ``z; z``, instead of merging it into ``z``.
- ``t-correction-z``: T-injection corrects outcome 1 with Z instead of S.
- ``t-tags-swapped``: T-injection tags its correction to run on outcome 0.
- ``encoder-short``: the encoder of the Steane code loses its last gate.
- ``round-tags-swapped``: a Steane round applies a check's destabilizer when the check gives 0.
- ``round-destabilizer``: a Steane round fixes each Z check with the next check's destabilizer.
  Not refuted, correctly: in the code space every check gives 0, so the fixup never runs.
- ``preparation-destabilizer``: the surface code prepares logical zero fixing each X check
  with the next check's destabilizer.

The wrong handler of Chapter 8 is ``wrong_handler.py``, and the wrong check
circuits are ``wrong_syndrome_extraction.py``.

    python benchmarks/broken_passes.py [case ...]
"""

import sys
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import cached_property
from unittest import mock

import qstack.passes.base as base
import qstack.passes.clifford_peephole as clifford_peephole
import qstack.passes.stabilizer_code as stabilizer_code
import qstack.passes.t_injection as t_injection
import qstack.verification.verifier as verifier
from qstack.dialect.cliffords import SOp, ZOp
from qstack.passes import (
    inject_syndrome_extraction,
    lower_steane,
    lower_t_injection,
    optimize_cliffords,
)
from qstack.passes.clifford_peephole import CliffordPeepholeOptimization
from qstack.passes.contracts import FIXUP_CASES
from qstack.passes.steane import SteaneLowering
from qstack.passes.surface_code import SurfaceCodeLowering
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_syrup
from qstack.verification import VerificationError

HSSH = """syrup 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
h q[0]; s q[0]; s q[0]; h q[0]; measure q[0] -> c[0];"""
"""S S is Z and H Z H is X, so the program measures 1; with S† for S it still does."""

FOUR_T = """syrup 0.1;
include "qstack/cliffords.inc";
include "qstack/magic.inc";
qubit[1] q; bit[1] c;
h q[0]; t q[0]; t q[0]; t q[0]; t q[0]; h q[0]; measure q[0] -> c[0];"""
"""Four T gates are Z, so the program measures 1."""

BELL = """syrup 0.1;
include "qstack/cliffords.inc";
qubit[2] q; bit[2] b;
h q[0]; cx q[0], q[1]; measure q[0] -> b[0]; measure q[1] -> b[1];"""


def shifted(destabilizers, indices):
    """The destabilizers with those at ``indices`` rotated by one among themselves."""
    words = list(destabilizers)
    for i, j in zip(indices, (*indices[1:], indices[0])):
        words[i] = destabilizers[j]
    return tuple(words)


class SteaneShiftedZFixes(SteaneLowering):
    @cached_property
    def checks(self):
        checks = super().checks
        return replace(checks, destabilizers=shifted(checks.destabilizers, range(len(checks.z_checks))))


class SurfaceShiftedXFixes(SurfaceCodeLowering):
    @cached_property
    def checks(self):
        checks = super().checks
        first = len(checks.z_checks)
        indices = range(first, first + len(checks.x_checks))
        return replace(checks, destabilizers=shifted(checks.destabilizers, indices))


@contextmanager
def s_cancels():
    """The peephole optimizer with S among the gates that are their own inverse, and no ``s; s`` to ``z`` case."""
    cancel = (*CliffordPeepholeOptimization._CANCEL, SOp)
    no_operation = type("NoOperation", (), {})
    with (
        mock.patch.object(CliffordPeepholeOptimization, "_CANCEL", cancel),
        mock.patch.object(clifford_peephole, "SOp", no_operation),
    ):
        yield


def swapped(tags):
    """The tags with the two fixup cases exchanged: ``fixup`` on 0 and ``done`` on 1."""
    other = dict(zip(FIXUP_CASES, reversed(FIXUP_CASES)))
    return tuple(replace(tag, label=other[tag.label]) for tag in tags)


def swapped_check_tags(operations, selector):
    return swapped(original_check_tags(operations, selector))


original_check_tags = stabilizer_code.check_tags


def without_last_gate(encoding):
    return original_encoder(encoding)[:-1]


original_encoder = base.encoder


def outcomes(compile_step, qubits, shots=100):
    """The outcomes of the program compiled with no rule backend, so the broken step is not checked."""
    registry = CallbackRegistry()
    with mock.patch.object(verifier, "installed_rule_backends", lambda: ()):
        step = compile_step(registry)
    histogram = Machine(num_qubits=qubits, registry=registry).eval(step, shots=shots).histogram()
    return step.status, dict(Counter(histogram))


def steane(source):
    return lambda registry: lower_steane(source, registry)


CASES = {
    "steane-s": (
        mock.patch.object(SteaneLowering, "_lower_s", SteaneLowering._lower_one_qubit),
        steane(compile_syrup(HSSH)),
        7,
    ),
    "peephole-ss": (
        s_cancels(),
        lambda registry: optimize_cliffords(compile_syrup(HSSH)),
        1,
    ),
    "t-correction-z": (
        mock.patch.object(t_injection, "SOp", ZOp),
        lambda registry: lower_t_injection(compile_syrup(FOUR_T), registry),
        2,
    ),
    "t-tags-swapped": (
        mock.patch.object(t_injection, "_CASE_TAGS", swapped(t_injection._CASE_TAGS)),
        lambda registry: lower_t_injection(compile_syrup(FOUR_T), registry),
        None,
    ),
    "encoder-short": (
        mock.patch.object(base, "encoder", without_last_gate),
        lambda registry: lower_steane(lower_t_injection(compile_syrup(FOUR_T), registry), registry),
        None,
    ),
    "round-tags-swapped": (
        mock.patch.object(stabilizer_code, "check_tags", swapped_check_tags),
        steane(inject_syndrome_extraction(compile_syrup(HSSH))),
        None,
    ),
    "round-destabilizer": (
        nullcontext(),
        lambda registry: SteaneShiftedZFixes().run(inject_syndrome_extraction(compile_syrup(HSSH))),
        None,
    ),
    "preparation-destabilizer": (
        nullcontext(),
        lambda registry: SurfaceShiftedXFixes(3).run(inject_syndrome_extraction(compile_syrup(BELL))),
        None,
    ),
}
"""Each case: the change, how to compile with it, and the qubits to run it on, if its outcomes are shown."""


def main(names):
    for name in names:
        change, compile_step, qubits = CASES[name]
        with change:
            if qubits is not None:
                status, histogram = outcomes(compile_step, qubits)
                print(f"{name}: compiled with no backend ({status}), outcomes {histogram}")
            try:
                step = compile_step(CallbackRegistry())
            except VerificationError as error:
                kinds = {rule.id: rule.kind for rule in error.result.witness.rules}
                refuted = [rule for rule in error.report.rules if rule.status == "REFUTED"]
                others = Counter(rule.status for rule in error.report.rules if rule.status != "REFUTED")
                print(f"{name}: REFUTED, {len(refuted)} of {len(error.report.rules)} rules; the others {dict(others)}")
                for rule in refuted:
                    print(f"  {kinds[rule.rule]} rule, by {rule.backend}: {rule.detail}")
                if not refuted:
                    print(f"  {error.report.detail}")
            else:
                print(f"{name}: {step.status}")


if __name__ == "__main__":
    main(sys.argv[1:] or list(CASES))
