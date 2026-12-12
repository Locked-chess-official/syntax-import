import importlib
import os
import shutil
import sys
import tempfile
import textwrap
import time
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


def offscreen(size=""):
    """A geometry string that keeps a test window out of the way: far off-screen where that works.

    macOS (Aqua) does not let a window leave the screen: it moves it back, and on a headless CI
    runner a window parked at -3000-3000 was followed by crashes inside Tk's update ("Bus error" /
    "Aborted") on several Python versions. There the window stays on the screen, near its top-left
    corner (where the drag-selection tests always put theirs)."""
    if sys.platform == "darwin":
        return size + "+40+40"
    return size + "-3000-3000"


# ---------------------------------------------------------------------------------------------------
# One Tk interpreter per test process.
#
# Creating and destroying a Tk() root for every test is fragile, and not only in this project:
#  * macOS (Aqua): a destroyed root's menu bar stays installed in the process-wide NSApplication; the
#    next update() enables its menu items through the destroyed interpreter and the process dies with
#    "Bus error" / "Aborted" / a segmentation fault inside update() (CPython gh-123204, gh-93042,
#    Tk ticket c18c36f8: "any destroy-root-then-run-the-event-loop sequence hits it").
#  * Windows, Tk 8.6 (Python <= 3.13): every Tk() reads ~30 library files again; on the CI runners that
#    sometimes fails ("couldn't read file .../tk8.6/icons.tcl: no such file or directory",
#    'invalid command name "tcl_findLibrary"').
# So the tests share one hidden root and build every window as a Toplevel of it. The interpreter is
# never destroyed while tests run; each test destroys only its own Toplevel.
# ---------------------------------------------------------------------------------------------------
_shared = {}


def shared_tk():
    """The hidden root of the test process (created once; creating it is retried: see above)."""
    import tkinter as tk
    root = _shared.get("root")
    if root is not None:
        return root
    last = None
    for attempt in range(4):
        try:
            root = tk.Tk()
            break
        except tk.TclError as exc:
            last = exc
            time.sleep(0.5 * (attempt + 1))
    else:
        raise last
    root.withdraw()
    _shared["root"] = root
    import atexit
    atexit.register(_destroy_shared)
    return root


def _destroy_shared():
    root = _shared.pop("root", None)
    if root is not None:
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass


def new_window():
    """A fresh top-level window of the shared interpreter, to be used where a Tk() root was."""
    import tkinter as tk
    return tk.Toplevel(shared_tk())


def pump_events(seconds=0.3):
    """Run the event loop of the shared interpreter for a moment (timers that outlived a window fire)."""
    root = shared_tk()
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.01)
