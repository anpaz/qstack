"""A lowering to atoms whose handler for ``x`` returns one ``sx`` instead of two.

Thesis: Section "Writing a pass" (Chapter 9).  The pass raises
VerificationError when it lowers a program with an ``x``; the report gives
the rule for ``x`` as refuted by Pauliverse and every other rule as verified.

    python benchmarks/wrong_handler.py
"""

from qstack.dialect.atoms import SxOp
from qstack.passes.cliffords2atoms import CliffordsToAtomsLowering
from qstack.surface import compile_qasm
from qstack.verification import VerificationError

PROGRAM = """QSTACKQASM 0.1;
include "qstack/cliffords.inc";
qubit[1] q; bit[1] c;
x q[0]; measure q[0] -> c[0];"""


class OneSxForX(CliffordsToAtomsLowering):
    """The lowering to atoms, with ``x`` lowered to a single ``sx``."""

    def _lower_x(self, source, operands, context):
        only = SxOp(operands[0])
        return self._finish(source, [only], only.result)


def main():
    try:
        OneSxForX().run(compile_qasm(PROGRAM))
    except VerificationError as error:
        print(error)
        kinds = {rule.id: rule.kind for rule in error.result.witness.rules}
        for rule in error.report.rules:
            print(f"  {kinds[rule.rule]:10} {rule.status:10} {rule.backend:12} {rule.detail}")
    else:
        raise SystemExit("the wrong handler was not refuted")


if __name__ == "__main__":
    main()
