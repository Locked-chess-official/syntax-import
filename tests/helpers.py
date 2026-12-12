import importlib
import os
import shutil
import sys
import tempfile
import textwrap
import unittest


class TempModulesMixin(unittest.TestCase):
    """Create syntax modules / scripts in a temporary directory and clean up afterwards."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="syntax_import_test_")
        sys.path.insert(0, self.tmp)
        self._mods_before = set(sys.modules)

    def tearDown(self):
        sys.path.remove(self.tmp)
        self._forget_test_modules()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _forget_test_modules(self):
        """Drop the modules this test imported from its temp dir (or the syntax_import package).

        Everything else stays loaded: removing tkinter / _tkinter / idlelib from sys.modules makes the
        next test import the _tkinter extension module a second time, which is not supported
        (on the Tk 8.6 builds of Python <= 3.13 it intermittently fails with "Can't find a usable
        tk.tcl / init.tcl" or hangs inside Tk, see tests/test_ci_support.py).
        """
        tmp = os.path.normcase(os.path.realpath(self.tmp)) + os.sep
        for name in set(sys.modules) - self._mods_before:
            mod = sys.modules.get(name)
            locations = [getattr(mod, "__file__", None)] + list(getattr(mod, "__path__", None) or [])
            in_tmp = any(loc and (os.path.normcase(os.path.realpath(loc)) + os.sep).startswith(tmp)
                         for loc in locations)
            if in_tmp or name == "syntax_import" or name.startswith("syntax_import."):
                sys.modules.pop(name, None)

    def write(self, relpath, content):
        path = os.path.join(self.tmp, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(content).lstrip("\n"))
        importlib.invalidate_caches()
        return path

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()
