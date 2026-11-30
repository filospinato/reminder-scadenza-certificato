import pytest


@pytest.fixture(autouse=True)
def isola_output_actions(monkeypatch):
    """I run sintetici non devono scrivere nel vero job summary della CI."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
