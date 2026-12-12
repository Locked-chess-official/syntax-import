"""Test bootstrap: always test the working-tree package in ``<repo>/src``, never an installed copy.

Imported for its side effects by ``tests/__init__.py`` (unittest discovery) and ``tests/conftest.py``
(pytest), so plain ``pytest``, ``python -m pytest`` and ``python -m unittest discover -s tests -t .``
all use ``src/syntax_import`` even if an older ``syntax_import`` is installed in site-packages.
"""

import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(REPO_ROOT, "src")


def use_src() -> None:
    """Put ``SRC`` first on ``sys.path`` and drop any ``syntax_import`` already imported from elsewhere."""
    norm_src = os.path.normcase(SRC)
    sys.path[:] = [p for p in sys.path if os.path.normcase(os.path.abspath(p or os.getcwd())) != norm_src]
    sys.path.insert(0, SRC)
    for name in [n for n in sys.modules if n == "syntax_import" or n.startswith("syntax_import.")]:
        mod = sys.modules[name]
        locations = [getattr(mod, "__file__", None)] + list(getattr(mod, "__path__", None) or [])
        if not any(loc and os.path.normcase(os.path.abspath(loc)).startswith(norm_src + os.sep)
                   for loc in locations):
            del sys.modules[name]


def subprocess_env(**extra) -> dict:
    """Environment for child interpreters (CLI tests): ``SRC`` first on PYTHONPATH."""
    env = dict(os.environ)
    old = env.get("PYTHONPATH")
    env["PYTHONPATH"] = SRC if not old else SRC + os.pathsep + old
    env.update(extra)
    return env


use_src()
