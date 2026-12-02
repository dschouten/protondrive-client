import os

import pytest


def pytest_collection_modifyitems(config, items):
    """Skip integration tests unless PDC_INTEGRATION=1 is set."""
    if os.environ.get("PDC_INTEGRATION") == "1":
        return
    skip = pytest.mark.skip(reason="integration test: set PDC_INTEGRATION=1 to run")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
