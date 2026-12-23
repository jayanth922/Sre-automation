import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _package_root in (_REPO_ROOT, _REPO_ROOT / "src", _REPO_ROOT / "evals"):
    if str(_package_root) not in sys.path:
        sys.path.insert(0, str(_package_root))

import pytest


@pytest.fixture(autouse=True)
def _spend_ledger(monkeypatch):
    """Every test meters against its own in-memory ledger, with no caps.

    Without this the guard would reach for Redis, find none and refuse every
    model call. Spend tests set their own caps over the same ledger.
    """
    from sre_agent import spend_guard

    monkeypatch.setenv(spend_guard.CAP_INCIDENT_ENV, spend_guard.CAP_OFF)
    monkeypatch.setenv(spend_guard.CAP_DAILY_ENV, spend_guard.CAP_OFF)
    ledger = spend_guard.InMemorySpendLedger()
    previous = spend_guard.use_ledger(ledger)
    spend_guard._REFUSALS.clear()
    try:
        yield ledger
    finally:
        spend_guard.use_ledger(previous)
        spend_guard._REFUSALS.clear()


@pytest.fixture
def saved():
    """Bind what one cluster saved, as the edge middleware does per request.

    `saved(namespace="shop")` replaces whatever was bound before it.
    """
    import relay_credentials

    before = relay_credentials._relay_credentials.set({})
    yield lambda **credentials: relay_credentials._relay_credentials.set(credentials)
    relay_credentials._relay_credentials.reset(before)


@pytest.fixture
def server(monkeypatch, saved):
    """executor_real's server module, loaded over a faked kubernetes client.

    Shared here, not imported from the module that builds it, so a test
    module's `server` parameter never shadows an import of the same name.
    """
    from test_executor_rollout import load_executor_server

    saved(namespace="meridian")
    return load_executor_server(monkeypatch)
