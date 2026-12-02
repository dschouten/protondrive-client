import os

import pytest


@pytest.fixture(autouse=True)
def _isolated_xdg(request, tmp_path_factory, monkeypatch):
    """Unit tests never touch the user's real config, cache, data or bookmarks.

    Integration tests keep the real environment: the CLI needs the user's session.
    """
    if "integration" in request.keywords:
        return
    base = tmp_path_factory.mktemp("xdg")
    for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        d = base / var.lower()
        d.mkdir()
        monkeypatch.setenv(var, str(d))


def pytest_collection_modifyitems(config, items):
    """Skip integration tests unless PDC_INTEGRATION=1 is set."""
    if os.environ.get("PDC_INTEGRATION") == "1":
        return
    skip = pytest.mark.skip(reason="integration test: set PDC_INTEGRATION=1 to run")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
