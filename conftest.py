"""Test defaults: no live NPPES calls from the Claim Status review step (tests that exercise it inject fakes)."""

import pytest


@pytest.fixture(autouse=True)
def _no_live_nppes(monkeypatch):
    monkeypatch.setenv("CLAIM_STATUS_NPPES_LOOKUP", "0")
