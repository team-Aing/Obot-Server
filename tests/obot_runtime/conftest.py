import sys

import pytest

from tests.obot_runtime.obot_pkg import purge_obot_modules


@pytest.fixture(autouse=True)
def _clean_obot_rag():
    """Generated-package tests import `obot_rag` from tmp dirs; never leak it between tests."""
    before = list(sys.path)
    yield
    purge_obot_modules()
    sys.path[:] = before
