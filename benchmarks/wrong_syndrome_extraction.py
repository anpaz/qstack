"""The Steane pass with the circuit that measures its first check changed in three ways.

Thesis: Section "The checker catches errors" (Chapter 10).  The first check
of the Steane code is Z on qubits 0, 1, 3 and 4.

- ``drop``: the circuit leaves qubit 4 out.  Refuted.
- ``logical``: the circuit measures logical Z, on all seven qubits.  Refuted.
- ``basis``: the circuit measures X on the same qubits.  Verified, correctly:
  the X and Z checks of the Steane code have the same supports, so the circuit
  measures another stabilizer, reads 0, and keeps the program's meaning.

    python benchmarks/wrong_syndrome_extraction.py
"""

from unittest import mock

import qstack.passes.stabilizer_code as stabilizer_code
from qstack.passes import inject_syndrome_extraction, lower_steane
from qstack.passes.steane import SteaneLowering
from qstack.runtime import CallbackRegistry
from qstack.surface import compile_qasm
from qstack.verification import VerificationError

PROGRAM = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
h q[0]; s q[0]; measure q[0] -> c[0];"""


def broken_kernel(mode):
    """``_syndrome_kernel`` with the circuit of check 0 changed as ``mode`` says."""
    original = stabilizer_code._syndrome_kernel
    logical_z = SteaneLowering().encoding.logical_z.lstrip("+-")

    def build(name, width, supports, *, phase):
        support = tuple(supports[0])
        if name.endswith("_check_0"):
            if mode == "drop":
                support = support[:-1]
            elif mode == "logical":
                support = tuple(i for i, letter in enumerate(logical_z) if letter == "Z")
            elif mode == "basis":
                phase = not phase
        return original(name, width, (support,), phase=phase)

    return build


def main():
    print("check 0 (support, measured in X):", SteaneLowering().checks._checks()[0])
    for mode in ("drop", "logical", "basis"):
        with mock.patch.object(stabilizer_code, "_syndrome_kernel", broken_kernel(mode)):
            try:
                step = lower_steane(inject_syndrome_extraction(compile_qasm(PROGRAM)), CallbackRegistry())
            except VerificationError as error:
                refuted = [rule for rule in error.report.rules if rule.status == "REFUTED"]
                print(f"{mode:8} REFUTED: " + "; ".join(f"{rule.backend}: {rule.detail}" for rule in refuted))
            else:
                print(f"{mode:8} {step.status}")


if __name__ == "__main__":
    main()
