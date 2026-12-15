import pytest

import qstack.verification.builder as builder
import qstack.verification.verifier as verifier
import qstack.verification.witness_check as witness_check


@pytest.fixture(autouse=True)
def _derive_every_rule_and_extract_every_site(monkeypatch):
    """Turn off rule reuse and reference forms as shortcuts, so a test fails if either would give another answer."""
    monkeypatch.setattr(builder, "CHECK_REUSED_RULES", True)
    monkeypatch.setattr(witness_check, "CHECK_REFERENCES", True)


@pytest.fixture
def no_installed_backends(monkeypatch):
    """Compile as if no rule backend were installed: each pass returns its step, unsupported, and never raises."""
    installed = verifier.installed_rule_backends()
    monkeypatch.setattr(verifier, "installed_rule_backends", lambda: ())
    return installed
