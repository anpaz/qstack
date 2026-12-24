"""QCEC's verdicts on the steps of qstack's passes."""

from qstack.verification import installed_rule_backends
from tests.support import encoder_verdict, t_state_step


def test_qcec_also_verifies_the_encoder_kernel():
    # The kernel's input is not encoded, so a backend for the identity encoding can check it.
    qcec = [b for b in installed_rule_backends() if b.name == "qcec"]
    _, *verdict = encoder_verdict(t_state_step(3), backends=qcec)
    assert verdict == ["VERIFIED", "qcec"]
