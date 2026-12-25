"""Helpers shared by the benchmark scripts: programs, a cold verdict cache, and the passes' step log."""

from __future__ import annotations

import csv
import logging
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass

from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm

PREPARE_ONE = """QSTACKQASM 0.1;
include "qstack/toy.inc";

extern repeat_until_one(bit) -> int;

def rotate(qubit q) {
  skew q;
}

def prepare_one(qubit q) {
  rotate(q);
  rotate(q);
  qubit[1] ancilla;
  bit m;
  entangle q, ancilla[0];
  measure ancilla[0] -> m;
  switch (repeat_until_one(m)) {
    case 0 { }
    case 1 { prepare_one(q); }
  }
}

qubit[1] q;
bit[1] c;
prepare_one(q[0]);
measure q[0] -> c[0];
"""
"""The program of ``examples/prepare_one.ipynb``: it returns 1, after as many attempts as it takes."""


def prepare_one_registry() -> CallbackRegistry:
    """A registry with the selector of :data:`PREPARE_ONE`, which stops once the ancilla reads 1."""
    registry = CallbackRegistry()
    registry.selector("repeat_until_one")(lambda bits: "0" if bits[0] == 1 else "1")
    return registry


def ghz(qubits: int):
    """A GHZ state on ``qubits`` qubits, as H and a chain of CNOTs, measured in the Z basis."""
    body = " ".join(["h q[0];", *(f"cx q[{i}], q[{i + 1}];" for i in range(qubits - 1))])
    measurements = " ".join(f"measure q[{i}] -> b[{i}];" for i in range(qubits))
    return compile_qasm(
        f'QSTACKQASM 0.1;\ninclude "qstack/cliffords.inc";\nqubit[{qubits}] q; bit[{qubits}] b;\n{body}\n{measurements}'
    )


@contextmanager
def cold_cache():
    """Check with an empty verdict cache: the cache lives under ``$XDG_CACHE_HOME/qstack``."""
    previous = os.environ.get("XDG_CACHE_HOME")
    with tempfile.TemporaryDirectory() as directory:
        os.environ["XDG_CACHE_HOME"] = directory
        try:
            yield
        finally:
            if previous is None:
                del os.environ["XDG_CACHE_HOME"]
            else:
                os.environ["XDG_CACHE_HOME"] = previous


@dataclass(frozen=True)
class StepLine:
    """One step as its pass logged it."""

    pass_id: str
    status: str
    rules: int
    compile_seconds: float
    check_seconds: float


class StepLog(logging.Handler):
    """Collect the line each pass logs for its step, from the ``qstack.passes`` logger."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.steps: list[StepLine] = []

    def emit(self, record):
        if not isinstance(record.args, tuple) or len(record.args) != 6:
            return
        pass_id, status, rules, compiling, checking, _detail = record.args
        self.steps.append(StepLine(pass_id, str(status), rules, compiling, checking))

    def __enter__(self):
        logger = logging.getLogger("qstack.passes")
        self._level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(self)
        return self

    def __exit__(self, *exc):
        logger = logging.getLogger("qstack.passes")
        logger.removeHandler(self)
        logger.setLevel(self._level)


FIELDS = ("cache", "pass", "status", "rules", "claims", "compile_s", "check_s")
"""The columns :func:`measure` gives each step."""


def measure(compile_steps, *, warm=False):
    """Compile with an empty verdict cache and, if ``warm``, again with the verdicts the first run left.

    ``compile_steps`` takes no arguments and returns the steps it compiled, in
    order.  Returns the steps of the last run and one row per step and run,
    with the columns of :data:`FIELDS`.
    """
    rows = []
    steps = []
    with cold_cache():
        for cache in ("cold", "warm") if warm else ("cold",):
            with StepLog() as log:
                steps = compile_steps()
            for step, line in zip(steps, log.steps, strict=True):
                rows.append(
                    {
                        "cache": cache,
                        "pass": line.pass_id,
                        "status": line.status,
                        "rules": line.rules,
                        "claims": len(step.witness.claims),
                        "compile_s": round(line.compile_seconds, 3),
                        "check_s": round(line.check_seconds, 3),
                    }
                )
    return steps, rows


def write_csv(path, fields, rows):
    """Write ``rows`` to ``path`` with the columns ``fields``."""
    with open(path, "w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
