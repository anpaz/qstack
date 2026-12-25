"""qstack's bit-flip repetition code lowers H to H on each copy, which is not a logical H.

Thesis: Section "The checker catches errors" (Chapter 10), and bug Q2 in the
thesis notes.  On the repeat-until-success program of ``examples/5.compile.ipynb``,
which uses H, the program compiled with no rule backend returns 1 on every
shot, as the source does, so a test of its outcomes passes.  With the
backends installed, the pass raises VerificationError and names the H rule.

    python benchmarks/rep3_defect.py [shots]
"""

import sys
from collections import Counter
from unittest import mock

import qstack.verification.verifier as verifier
from qstack.passes import lower_toy_to_clifford_t
from qstack.passes.rep3_bit import lower_rep3_bit
from qstack.runtime import CallbackRegistry, Machine
from qstack.surface import compile_qasm
from qstack.verification import VerificationError

PROGRAM = """QSTACKQASM 0.1;
include "qstack/toy.inc";

extern repeat_until_zero(bit) -> int;

def prepare_zero(qubit q) {
  qubit[1] ancilla;
  bit m;
  mix q;
  entangle q, ancilla[0];
  measure ancilla[0] -> m;
  switch (repeat_until_zero(m)) {
    case 0 { }
    case 1 { prepare_zero(q); }
  }
}

qubit[1] q;
bit[1] c;
prepare_zero(q[0]);
flip q[0];
measure q[0] -> c[0];
"""


def main(shots):
    registry = CallbackRegistry()
    registry.selector("repeat_until_zero")(lambda bits: "0" if bits[0] == 0 else "1")
    clifford = lower_toy_to_clifford_t(compile_qasm(PROGRAM))
    print("source:", dict(Counter(Machine(num_qubits=4, registry=registry).eval(clifford, shots=shots).histogram())))

    with mock.patch.object(verifier, "installed_rule_backends", lambda: ()):
        unchecked = lower_rep3_bit(clifford, registry)
    outcomes = Machine(num_qubits=12, registry=registry).eval(unchecked, shots=shots).histogram()
    print(f"rep3_bit with no backend ({unchecked.status}):", dict(Counter(outcomes)))

    try:
        lower_rep3_bit(clifford, registry)
    except VerificationError as error:
        print(error)
        kinds = {rule.id: rule for rule in error.result.witness.rules}
        for rule in error.report.rules:
            if rule.status == "REFUTED":
                operations = [op.name for op in kinds[rule.rule].source.operations]
                print(f"  refuted by {rule.backend}: {operations} {rule.detail}")
    else:
        raise SystemExit("rep3_bit was not refuted")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1000)
