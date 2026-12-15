"""QCEC's verdicts on the steps of qstack's passes."""

from qstack.verification import installed_rule_backends
from tests.support import t_factory_steps, t_factory_verdict


def test_qcec_also_verifies_the_t_factory_encoder():
    qcec = [b for b in installed_rule_backends() if b.name == "qcec"]
    _, encoder_step = t_factory_steps(3)
    assert t_factory_verdict(encoder_step, "encoder", backends=qcec) == ("VERIFIED", "VERIFIED", "qcec")
