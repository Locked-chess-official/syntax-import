import os
import subprocess
import sys
import unittest

import syntax_import

from .helpers import TempModulesMixin

import syntax_import.examples

# works both for an installed package and for a source checkout on sys.path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(syntax_import.__file__)))
EXAMPLES = os.path.dirname(os.path.abspath(syntax_import.examples.__file__))


def run_cli(*args):
    env = dict(os.environ, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, "-m", "syntax_import", *args], capture_output=True,
                          text=True, encoding="utf-8", env=env, cwd=EXAMPLES)


class CliTests(unittest.TestCase):
    def test_examples_run(self):
        for name, expected in [
            ("hello_unless.spy", "1 is odd"),
            ("hello_pipe.spy", "the fox dog over lazy quick brown jumps"),
            ("hello_combo.spy", "max: 3"),
            ("use_import_hook.spy", "2.5"),
        ]:
            with self.subTest(name=name):
                r = run_cli(os.path.join(EXAMPLES, name))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(expected, r.stdout)

    def test_argv(self):
        r = run_cli(os.path.join(EXAMPLES, "hello_unless.spy"), "x", "--flag")
        self.assertIn("['x', '--flag']", r.stdout)

    def test_error_traceback_shows_original_lines(self):
        path = os.path.join(EXAMPLES, "error_demo.spy")
        r = run_cli("--no-color", path)
        self.assertEqual(r.returncode, 1)
        self.assertIn('error_demo.spy", line 13', r.stderr)
        self.assertIn("data |> boom", r.stderr)
        self.assertIn('error_demo.spy", line 5, in boom', r.stderr)
        self.assertNotIn("core.py", r.stderr)

    def test_show_modified(self):
        r = run_cli("--no-color", "--show-modified", os.path.join(EXAMPLES, "error_demo.spy"))
        self.assertIn("<syntax import syntax_import.examples.pipe>", r.stderr)
        self.assertIn("data | __pipe__ | boom", r.stderr)

    def test_dump(self):
        r = run_cli("--dump", os.path.join(EXAMPLES, "hello_combo.spy"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("if not (items | __pipe__ | len):", r.stdout)

    def test_directive_error_exit_code(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".spy", delete=False, encoding="utf-8") as f:
            f.write("x = 1\nsyntax import syntax_import.examples.unless\n")
        try:
            r = run_cli("--no-color", f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(r.returncode, 1)
        self.assertIn("line 2", r.stderr)
        self.assertIn("SyntaxError", r.stderr)


class ImportHookTests(TempModulesMixin):
    def tearDown(self):
        syntax_import.uninstall_import_hook()
        super().tearDown()

    def test_import_spy_module_and_package(self):
        self.write("hooked_mod.spy", "syntax import syntax_import.examples.pipe\nvalue = [1, 2, 3] |> sum\n")
        self.write("hooked_pkg/__init__.spy", "syntax import syntax_import.examples.unless\nflag = 1\nunless flag:\n    flag = 2\n")
        self.write("hooked_pkg/sub.spy", "from . import flag\ndoubled = flag * 2\n")
        with self.assertRaises(ImportError):
            import hooked_mod  # type: ignore
        f1 = syntax_import.install_import_hook()
        self.assertIs(syntax_import.install_import_hook(), f1)   # installing twice is harmless
        import hooked_mod  # type: ignore
        import hooked_pkg.sub  # type: ignore
        self.assertEqual(hooked_mod.value, 6)
        self.assertEqual(hooked_mod.__name__, "hooked_mod")
        self.assertEqual(hooked_pkg.sub.doubled, 2)

    def test_runtime_error_in_imported_module_maps_lines(self):
        import traceback
        self.write("boom_mod.spy", "syntax import syntax_import.examples.pipe\nx = [1]\n    |> len\ny = 1 / 0\n")
        syntax_import.install_import_hook()
        try:
            import boom_mod  # type: ignore
        except ZeroDivisionError as exc:
            fr = traceback.extract_tb(exc.__traceback__)[-1]
        else:
            self.fail("boom_mod did not raise ZeroDivisionError")
        self.assertTrue(fr.filename.endswith("boom_mod.spy"))
        self.assertEqual((fr.lineno, fr.line), (4, "y = 1 / 0"))


if __name__ == "__main__":
    unittest.main()
