"""Tests of the CI support code: the skip policy, module cleanup between tests and the run_tests.py driver."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from . import skip_policy
from .helpers import TempModulesMixin

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(REPO, ".github", "scripts", "run_tests.py")


class SkipPolicyTest(unittest.TestCase):
    def allowed(self, reason, platform="linux", version=(3, 15)):
        with mock.patch.object(sys, "platform", platform), mock.patch.object(sys, "version_info", version):
            return skip_policy.is_allowed(reason)[0]

    def test_broken_environment_skips_are_failures(self):
        for reason in ("Tk not available: Can't find a usable tk.tcl",
                       "Tk not available: no display name and no $DISPLAY environment variable",
                       "tkinter/idlelib not available: No module named '_tkinter'"):
            for platform in ("linux", "win32", "darwin"):
                self.assertFalse(self.allowed(reason, platform), (reason, platform))

    def test_unknown_skips_are_failures(self):
        self.assertFalse(self.allowed("flaky on Tuesdays"))

    def test_version_specific_skip(self):
        reason = "no colored tracebacks before 3.13"
        self.assertTrue(self.allowed(reason, version=(3, 9)))
        self.assertFalse(self.allowed(reason, version=(3, 13)))

    def test_small_screen_toolbar_skip_is_gone(self):
        # the toolbar now fits a 1024x768 screen (tests/test_idle_toolbar_search.py), so that skip is a failure
        reason = "screen 1024x768 is too small for the whole toolbar (needs 1014 px, window limit 921 px)"
        for platform in ("linux", "win32", "darwin"):
            self.assertFalse(self.allowed(reason, platform=platform), platform)

    def test_reason_of(self):
        self.assertEqual(skip_policy.reason_of(("f.py", 3, "Skipped: Tk not available: x")), "Tk not available: x")


class ModuleCleanupTest(unittest.TestCase):
    """TempModulesMixin must forget the test's own modules but never unload other imports
    (tkinter / _tkinter / idlelib: re-importing _tkinter is what broke the Tk 8.6 CI jobs)."""

    def test_cleanup_is_selective(self):
        sys.modules.pop("graphlib", None)
        seen = {}

        class Inner(TempModulesMixin):
            def runTest(self):
                self.write("ci_support_tmpmod.py", "VALUE = 1\n")
                import ci_support_tmpmod  # noqa: F401
                import graphlib  # noqa: F401  (a stdlib module no other test imports)

        result = unittest.TestResult()
        Inner().run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        try:
            seen["tmp"] = "ci_support_tmpmod" in sys.modules
            seen["stdlib"] = "graphlib" in sys.modules
        finally:
            sys.modules.pop("graphlib", None)
        self.assertEqual(seen, {"tmp": False, "stdlib": True})

    def test_tkinter_stays_loaded(self):
        try:
            import tkinter  # noqa: F401
        except ImportError:
            self.skipTest("tkinter is not installed in this Python (not a Tk problem of the repository)")
        before = {n for n in sys.modules if n == "tkinter" or n.startswith(("tkinter.", "idlelib"))} | {"_tkinter"}
        before &= set(sys.modules)

        class Inner(TempModulesMixin):
            def runTest(self):
                import tkinter.ttk  # noqa: F401

        result = unittest.TestResult()
        Inner().run(result)
        self.assertTrue(result.wasSuccessful())
        self.assertTrue(before <= set(sys.modules), before - set(sys.modules))
        self.assertIn("tkinter.ttk", sys.modules)


class SharedRootTests(unittest.TestCase):
    def test_tests_never_create_their_own_root(self):
        """One Tk interpreter per process (see tests/helpers.py): a test that calls Tk() itself brings
        back the macOS / Windows crashes that a destroyed root causes."""
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        pattern = re.compile(r"\bTk\(\)")
        offenders = []
        for name in sorted(os.listdir(here)):
            if name.endswith(".py") and name not in ("helpers.py", "test_ci_support.py"):
                with open(os.path.join(here, name), encoding="utf-8") as f:
                    for number, line in enumerate(f, 1):
                        if pattern.search(line):
                            offenders.append("%s:%d" % (name, number))
        self.assertEqual(offenders, [])

    def test_tests_never_withdraw_a_window(self):
        """A withdrawn Toplevel hung the first update() on macOS / Tk 8.6 (see GuiSmokeTest): windows are
        placed with helpers.offscreen() instead. Only the hidden shared root (helpers.py) is withdrawn."""
        import re
        here = os.path.dirname(os.path.abspath(__file__))
        pattern = re.compile(r"\.withdraw\(\)")
        offenders = []
        for name in sorted(os.listdir(here)):
            if name.endswith(".py") and name not in ("helpers.py", "test_ci_support.py"):
                with open(os.path.join(here, name), encoding="utf-8") as f:
                    for number, line in enumerate(f, 1):
                        if pattern.search(line):
                            offenders.append("%s:%d" % (name, number))
        self.assertEqual(offenders, [])


class GuiSharedRootTest(unittest.TestCase):
    def test_windows_share_one_interpreter_that_outlives_them(self):
        try:
            from .helpers import new_window, shared_tk
            root = shared_tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        first, second = new_window(), new_window()
        self.assertIs(shared_tk(), root)
        self.assertEqual(str(first.tk), str(second.tk))
        first.destroy()
        self.assertEqual(second.winfo_exists(), 1)
        second.destroy()
        self.assertEqual(root.winfo_exists(), 1)       # the interpreter is still alive
        third = new_window()
        third.update()
        third.destroy()


def load_driver():
    spec = importlib.util.spec_from_file_location("ci_run_tests", DRIVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DriverTest(unittest.TestCase):
    """run_tests.py with a toy test suite: a hang is killed, named, and the other tests still run."""

    SUITE = textwrap.dedent('''
        import os, time, unittest

        class T(unittest.TestCase):
            def test_a_ok(self):
                pass

            def test_b_hangs(self):
                time.sleep(120)

            def test_c_ok(self):
                pass

            def test_d_flaky(self):
                marker = os.environ["TOY_MARKER"]
                if not os.path.exists(marker):
                    open(marker, "w").close()
                    self.fail("first time")
    ''')

    def run_driver(self, suite, extra=()):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "toy"))
            with open(os.path.join(d, "pytest.ini"), "w") as f:      # makes d the rootdir
                f.write("[pytest]\n")
            for name in ("__init__.py", "test_toy.py"):
                with open(os.path.join(d, "toy", name), "w") as f:
                    f.write(suite if name == "test_toy.py" else "")
            env = dict(os.environ, TOY_MARKER=os.path.join(d, "marker"), GITHUB_ACTIONS="",
                       PYTHONPATH="", SYNTAX_IMPORT_STRICT_SKIPS="")
            env.pop("GITHUB_STEP_SUMMARY", None)
            proc = subprocess.run([sys.executable, DRIVER, "--tests", "toy", "--timeout", "0", *extra],
                                  cwd=d, env=env, capture_output=True, text=True, timeout=120)
            return proc.returncode, proc.stdout + proc.stderr

    def test_hang_is_killed_named_and_rest_runs(self):
        code, out = self.run_driver(self.SUITE, ["--idle-timeout", "4"])
        self.assertEqual(code, 1, out)                       # the hung test fails again on its rerun
        self.assertIn("killing the process tree", out)
        self.assertIn("Hung or crashed tests", out)
        self.assertIn("toy/test_toy.py::T::test_b_hangs", out)
        self.assertIn("toy/test_toy.py::T::test_c_ok PASSED", out)   # ran in the "remaining" process
        self.assertIn("test_d_flaky", out)

    def test_warnings_summary_is_not_a_running_test(self):
        driver = load_driver()
        nodeid = "tests/test_x.py::T::test_run"
        lines = [nodeid + " PASSED [100%]", "",
                 "============================== warnings summary ===============================",
                 nodeid,
                 "  threading.py:317: RuntimeWarning: the Tcl interpreter is leaked",
                 "",
                 "======================= 1 passed, 1 warning in 0.10s ======================="]
        res = driver.Result(0, lines, None)
        self.assertIsNone(res.inflight)
        self.assertEqual(res.statuses, {nodeid: "PASSED"})
        # a run that stopped before its result line still reports the test that was running
        res = driver.Result(1, [nodeid], None)
        self.assertEqual(res.inflight, nodeid)

    def test_crash_line_names_the_running_test(self):
        driver = load_driver()
        nodeid = "tests/test_x.py::T::test_update"
        lines = ["tests/test_x.py::T::test_before PASSED [ 50%]",
                 nodeid + " Fatal Python error: Bus error", "", "Thread 0x01 (most recent call first):"]
        res = driver.Result(-10, lines, None)
        self.assertEqual(res.inflight, nodeid)
        self.assertEqual(res.fatal, "Bus error")
        self.assertIn("Bus error", res.why_ended)
        self.assertEqual(res.statuses, {"tests/test_x.py::T::test_before": "PASSED"})

    def test_crashing_process_is_survived(self):
        suite = textwrap.dedent('''
            import os, unittest

            class T(unittest.TestCase):
                def test_a_ok(self):
                    pass

                def test_b_crashes_once(self):
                    marker = os.environ["TOY_MARKER"]
                    if not os.path.exists(marker):
                        open(marker, "w").close()
                        os.abort()

                def test_c_ok(self):
                    pass
        ''')
        code, out = self.run_driver(suite)
        self.assertEqual(code, 0, out)                      # passed on its rerun
        self.assertIn("Fatal Python error", out)
        self.assertIn("toy/test_toy.py::T::test_c_ok PASSED", out)   # not lost with the crashed process
        self.assertIn("Flaky", out)
        self.assertIn("test_b_crashes_once", out)

    def test_unfinished_test_line_is_echoed_and_awaited_test_is_named(self):
        """With -v pytest prints a test's id before it runs, without a newline. The driver must show it at
        once and say which test it waits for, and a killed run must still count it as the running one."""
        import io
        import contextlib
        driver = load_driver()
        code = ("import sys, time; sys.stdout.write('tests/t.py::T::test_slow '); sys.stdout.flush(); time.sleep(4)")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = driver.execute([sys.executable, "-c", code], "unit", idle=3, total=0, heartbeat=1)
        text = out.getvalue()
        self.assertIn("tests/t.py::T::test_slow ", text)
        self.assertIn("still waiting for: tests/t.py::T::test_slow", text)
        self.assertIn("killing the process tree", text)
        self.assertEqual(res.inflight, "tests/t.py::T::test_slow")
        self.assertTrue(res.killed)

    def test_per_test_timeout_dumps_all_stacks_and_the_test_is_rerun(self):
        have_plugin = importlib.util.find_spec("pytest_timeout") is not None
        if not have_plugin and os.environ.get("CI"):
            raise AssertionError("pytest-timeout is installed in CI: the per-test watchdog cannot be tested without it")
        # Without the plugin (a local run; installing it is not required) the per-test timeout is not active,
        # so the driver's own idle watchdog has to notice the stalled test instead.
        suite = textwrap.dedent('''
            import os, threading, time, unittest

            class T(unittest.TestCase):
                def test_a_ok(self):
                    pass

                def test_b_stalls_once(self):
                    marker = os.environ["TOY_MARKER"]
                    threading.Thread(target=time.sleep, args=(60,), daemon=True, name="helper-thread").start()
                    if not os.path.exists(marker):
                        open(marker, "w").close()
                        time.sleep(120)

                def test_c_ok(self):
                    pass
        ''')
        if have_plugin:
            code, out = self.run_driver(suite, ["--timeout", "6", "--idle-timeout", "100", "--heartbeat", "2"])
        else:
            code, out = self.run_driver(suite, ["--idle-timeout", "8", "--heartbeat", "2"])
        self.assertEqual(code, 0, out)                              # the rerun of the stalled test passes
        if have_plugin:
            self.assertIn("Timeout", out)                           # pytest-timeout fired
            self.assertIn("time.sleep(120)", out)                   # ... and showed where the test sits
            self.assertIn("helper-thread", out)                     # ... in every thread
        else:
            self.assertIn("killing the process tree", out)          # the idle watchdog fired
        self.assertIn("still waiting for: toy/test_toy.py::T::test_b_stalls_once", out)
        self.assertIn("toy/test_toy.py::T::test_c_ok PASSED", out)  # not lost
        self.assertIn("Flaky", out)

    def test_flaky_test_passes_on_rerun(self):
        suite = self.SUITE.replace("time.sleep(120)", "pass")
        code, out = self.run_driver(suite)
        self.assertEqual(code, 0, out)
        self.assertIn("Flaky", out)
        self.assertIn("test_d_flaky", out)


if __name__ == "__main__":
    unittest.main()
