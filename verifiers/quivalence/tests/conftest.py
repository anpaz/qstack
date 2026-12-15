"""Run from the qstack repository's root, as part of its suite; left out when quivalence is not installed."""

from qstack.verification import installed_rule_backends

if "quivalence" not in {backend.name for backend in installed_rule_backends()}:
    collect_ignore_glob = ["test_*.py"]
