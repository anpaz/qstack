r"""End-to-end test for the toy-ISA biased Bell program.

Mirrors ``examples/2.bell-biased.ipynb``: `skew` followed by `entangle`
should yield a biased Bell state with $|11\rangle$ at $\sin^2(3\pi/8) \approx 85\%$.
"""

from qstack.runtime import Machine
from qstack.surface.lowering import lower
from qstack.surface.parser import parse
from qstack.validation import validate_module

_PROGRAM = """
QSTACKQASM 0.1;
include "qstack/toy.inc";

qubit[2] q;
bit[2] c;
skew q[0];
entangle q[0], q[1];
measure q[0] -> c[0];
measure q[1] -> c[1];
"""


def test_bell_biased_module_verifies() -> None:
    module = lower(parse(_PROGRAM))
    validate_module(module)


def test_bell_biased_concentrates_on_one_one() -> None:
    module = lower(parse(_PROGRAM))
    machine = Machine(num_qubits=4)
    hist = dict(machine.eval(module, shots=4000).histogram())
    # Only the parallel Bell outcomes are reachable.
    assert set(hist.keys()) <= {(0, 0), (1, 1)}
    # skew sends sin^2(3pi/8) ~ 85% of the population to |11>.
    p11 = hist.get((1, 1), 0) / 4000
    assert 0.82 < p11 < 0.89, f"|11> fraction {p11} outside [0.82, 0.89]"
