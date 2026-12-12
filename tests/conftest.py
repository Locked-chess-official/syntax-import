# Make sure pytest imports the working-tree src/syntax_import (see tests/_bootstrap.py).
import os
import sys

# Loaded before the test modules are imported; works whether pytest names this file
# ``tests.conftest`` or a top-level ``conftest``.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _bootstrap  # noqa: E402,F401

sys.path.remove(os.path.dirname(os.path.abspath(__file__)))
