"""Run from the qstack repository's root, as part of its suite; left out when qcec is not installed."""

from qstack.verification import installed_rule_backends

if "qcec" not in {backend.name for backend in installed_rule_backends()}:
    collect_ignore_glob = ["test_*.py"]
