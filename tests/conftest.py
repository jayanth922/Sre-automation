import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _package_root in (_REPO_ROOT, _REPO_ROOT / "src", _REPO_ROOT / "evals"):
    if str(_package_root) not in sys.path:
        sys.path.insert(0, str(_package_root))

import pytest


@pytest.fixture
def server(monkeypatch):
    """executor_real's server module, loaded over a faked kubernetes client.

    Shared here, not imported from the module that builds it, so a test
    module's `server` parameter never shadows an import of the same name.
    """
    from test_executor_rollout import load_executor_server

    return load_executor_server(monkeypatch)
