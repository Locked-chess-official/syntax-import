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
        for name in set(sys.modules) - self._mods_before:
            del sys.modules[name]
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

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
