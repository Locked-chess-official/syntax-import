# Make sure pytest imports the working-tree src/syntax_import (see tests/_bootstrap.py).
import os
import sys

# Loaded before the test modules are imported; works whether pytest names this file
# ``tests.conftest`` or a top-level ``conftest``.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bootstrap  # noqa: E402,F401

sys.path.remove(os.path.dirname(os.path.abspath(__file__)))


def pytest_configure(config):
    config.addinivalue_line("markers", "gui: needs Tk and a display (test classes named Gui*); "
                                       "select with -m gui, leave out with -m \"not gui\"")


def pytest_collection_modifyitems(items):
    """Mark the tests of every class named Gui* with ``gui``, so CI can run them separately."""
    import pytest
    for item in items:
        cls = getattr(item, "cls", None)
        if cls is not None and cls.__name__.startswith("Gui"):
            item.add_marker(pytest.mark.gui)


import pytest  # noqa: E402


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """CI (SYNTAX_IMPORT_STRICT_SKIPS=1): a skip that is not allowed by tests/skip_policy.py is a failure."""
    if not os.environ.get("SYNTAX_IMPORT_STRICT_SKIPS"):
        yield
        return
    outcome = yield
    rep = outcome.get_result()
    if rep.skipped and not hasattr(rep, "wasxfail"):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            import skip_policy
        finally:
            sys.path.remove(os.path.dirname(os.path.abspath(__file__)))
        reason = skip_policy.reason_of(rep.longrepr)
        allowed, why = skip_policy.is_allowed(reason)
        if not allowed:
            rep.outcome = "failed"
            rep.longrepr = "Unexpected skip (CI treats it as a failure): %s\n%s" % (reason, why)
