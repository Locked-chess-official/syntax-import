"""Tests of the idle editor's worker process: protocol, steps, coloring data, error labels, the
step-1 cache inside the worker, and the restart policy (Clear cache, changed code, changed sys.path
folders, crash, hang), including that no worker process is left behind."""

import io
import os
import subprocess
import sys
import textwrap
import time
import unittest

from syntax_import.idle import client, model
from syntax_import.idle.protocol import ProtocolError, read_message, write_message

from . import _bootstrap
from .helpers import TempModulesMixin

PIPE_SRC = "syntax import syntax_import.examples.pipe\nx = [3, 1, 2]\ny = x |> sorted\n"
UNLESS_BAD = "syntax import syntax_import.examples.unless\nunless x\n    pass\n"

VERSIONED = '''
def text_editor(text, original_text, context):
    return text.replace("word", repr("VERSION")), None

def ast_editor(tree, line_map, context):
    return tree
'''


def process_alive(pid):
    """True while the process exists (and has not exited)."""
    if pid is None:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)   # SYNCHRONIZE | QUERY_LIMITED
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102          # WAIT_TIMEOUT: running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:   # a zombie child of ours counts as gone
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def wait_dead(pid, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(0.1)
    return False


class ProtocolTests(unittest.TestCase):
    def test_round_trip(self):
        buf = io.BytesIO()
        write_message(buf, {"id": 1, "text": "ünïcode\nline"})
        write_message(buf, {"id": 2})
        buf.seek(0)
        self.assertEqual(read_message(buf), {"id": 1, "text": "ünïcode\nline"})
        self.assertEqual(read_message(buf), {"id": 2})
        self.assertIsNone(read_message(buf))        # clean end of the channel

    def test_malformed(self):
        for data in (b"abc\n{}", b"10\n{}", b"2\n[]"):
            with self.subTest(data=data):
                with self.assertRaises(ProtocolError):
                    read_message(io.BytesIO(data))


class WorkerTests(TempModulesMixin):
    def setUp(self):
        super().setUp()
        self.session = client.WorkerSession(timeout=60)
        self.addCleanup(self.session.close)

    def script(self, name, text):
        """A script in the temp folder: the worker imports modules from the script's folder."""
        return self.write(name, text), text

    def test_steps_and_cache_reuse_inside_the_worker(self):
        s = self.session
        res, err = s.step_to_python(PIPE_SRC, "p.spy")
        self.assertIsNone(err)
        self.assertEqual(res.module_name, "syntax_import.examples.pipe")
        self.assertIn("__pipe__", res.new_text)
        self.assertEqual(res.mapping_rows()[0], (1, 1))
        self.assertEqual(s.last_cache, {"runs": 1, "hits": 0})
        pid = s.pid
        for hits in (1, 2):
            cmp, err = s.step_ast(PIPE_SRC, "p.spy")
            self.assertIsNone(err)
            self.assertTrue(cmp.changed)
            self.assertIn("__pipe__", cmp.before_dump)
            self.assertNotIn("__pipe__", cmp.after_dump)
            self.assertTrue(all(isinstance(k, int) for k in cmp.marks_after))
            self.assertEqual(s.last_cache, {"runs": 1, "hits": hits})   # step 1 was not rerun
        self.assertEqual(s.pid, pid)
        cmp, err = s.step_ast(PIPE_SRC, "p.spy", include_attributes=True)
        self.assertIn("lineno", cmp.after_dump)

    def test_plain_python(self):
        res, err = self.session.step_to_python("x = 1\n", "p.py")
        self.assertFalse(res.has_directive)
        cmp, err = self.session.step_ast("x = 1\n", "p.py")
        self.assertIsNone(cmp.module_name)
        self.assertFalse(cmp.changed)

    def test_coloring_data(self):
        src = "syntax import syntax_import.examples.combo\nx = 1\n"
        name, spec, err = self.session.coloring(src, "c.spy", (), ["KEYWORD", "STRING"])
        self.assertEqual((name, err), ("syntax_import.examples.combo", None))
        self.assertEqual(spec.sources, ["syntax_import.examples.combo"])
        self.assertEqual(spec.tags["SI_DIRECTIVE"], "KEYWORD")
        self.assertIn("SYNTAX_EXT", spec.tags.values())
        self.assertTrue(all(isinstance(p, str) for p in spec.patterns))
        name, spec, err = self.session.coloring("syntax import no_such_mod_xyz\n", "c.spy")
        self.assertIsNotNone(err)
        self.assertEqual(spec.sources, [])

    def test_error_labels(self):
        s = self.session
        cases = [("x = 1\nsyntax import a\n", "directive"),
                 ("syntax import no_such_mod_xyz\n", "syntax module"),
                 (UNLESS_BAD, "text_editor"),
                 ("syntax import syntax_import.examples.pipe\nx = |> 1\n", "ast.parse")]
        for src, stage in cases:
            with self.subTest(stage=stage):
                res, err = s.step_to_python(src, "e.spy")
                self.assertEqual((err.step, err.stage), ("to python", stage))
                self.assertNotIn("\x1b", err.text)
                cmp, err = s.step_ast(src, "e.spy")       # surfaced by step 2: still step 1
                self.assertIsNone(cmp)
                self.assertEqual((err.step, err.stage), ("to python", stage))
        res, err = s.step_to_python(UNLESS_BAD, "u.spy")
        self.assertEqual((err.lineno, err.exc_type), (2, "SyntaxError"))
        self.assertIn("missing a colon", err.message)
        self.write("bad_ast.py", '''
def text_editor(text, original_text, context):
    return text, None
def ast_editor(tree, line_map, context):
    raise ValueError("ast_editor broke")
''')
        path, src = self.script("a.spy", "syntax import bad_ast\nx = 1\n")
        cmp, err = s.step_ast(src, path)
        self.assertEqual((err.step, err.stage, err.exc_type), ("AST", "ast_editor", "ValueError"))
        self.assertIn("ast_editor broke", err.text)

    def test_module_output_does_not_corrupt_the_channel(self):
        self.write("noisy.py", '''
import os, sys
def text_editor(text, original_text, context):
    print("hello from print " * 50)
    sys.__stdout__.write("to the real stdout\\n")
    sys.__stdout__.flush()
    os.write(1, b"12\\n{garbage}\\n")
    return text.replace("word", "1"), None
def ast_editor(tree, line_map, context):
    print("ast says hi")
    return tree
''')
        path, src = self.script("n.spy", "syntax import noisy\nx = word\n")
        res, err = self.session.step_to_python(src, path)
        self.assertIsNone(err)
        self.assertIn("x = 1", res.new_text)
        self.assertIn("hello from print", self.session.last_output)
        cmp, err = self.session.step_ast(src, path)
        self.assertIsNone(err)
        self.assertIn("ast says hi", self.session.last_output)

    def test_clear_restarts_the_worker(self):
        s = self.session
        s.step_to_python(PIPE_SRC, "p.spy")
        old = s.pid
        s.clear("p.spy", ())
        self.assertNotEqual(s.pid, old)
        self.assertTrue(wait_dead(old))
        self.assertEqual(s.restart_reasons[-1], "Clear cache")
        s.step_ast(PIPE_SRC, "p.spy")
        self.assertEqual(s.last_cache, {"runs": 1, "hits": 0})     # a fresh, empty cache

    def test_clear_picks_up_an_edited_module(self):
        mod = self.write("versioned.py", VERSIONED.replace("VERSION", "v1"))
        path, src = self.script("v.spy", "syntax import versioned\nx = word\n")
        s = self.session
        self.assertIn("'v1'", s.step_to_python(src, path)[0].new_text)
        with open(mod, "w", encoding="utf-8") as f:
            f.write(VERSIONED.replace("VERSION", "version-two"))
        # same file text, no Clear cache: the worker keeps the module it imported
        self.assertIn("v1", s.step_ast(src, path)[0].after_dump)
        s.clear(path, ())
        self.assertIn("'version-two'", s.step_to_python(src, path)[0].new_text)

    def test_changed_file_code_restarts_the_worker(self):
        mod = self.write("versioned.py", VERSIONED.replace("VERSION", "v1"))
        path, src = self.script("v.spy", "syntax import versioned\nx = word\n")
        s = self.session
        s.step_to_python(src, path)
        old = s.pid
        s.step_ast(src, path)                    # unchanged text: same worker, cached step 1
        self.assertEqual((s.pid, s.last_cache), (old, {"runs": 1, "hits": 1}))
        with open(mod, "w", encoding="utf-8") as f:
            f.write(VERSIONED.replace("VERSION", "version-two"))
        res, err = s.step_to_python(src + "y = word\n", path)       # the edited file's code changed
        self.assertNotEqual(s.pid, old)
        self.assertTrue(wait_dead(old))
        self.assertEqual(s.restart_reasons[-1], "the file's code changed")
        self.assertIn("'version-two'", res.new_text)

    def test_coloring_does_not_restart_on_typing(self):
        s = self.session
        s.step_to_python(PIPE_SRC, "p.spy")
        pid = s.pid
        s.coloring(PIPE_SRC + "z = 1\n", "p.spy", (), ["KEYWORD"])
        self.assertEqual(s.pid, pid)

    def test_sys_path_change_restarts_the_worker(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", VERSIONED.replace("VERSION", "hidden"))
        src = "syntax import hidden_syntax\nx = word\n"
        s = self.session
        res, err = s.step_to_python(src, "h.spy")
        self.assertEqual(err.stage, "syntax module")
        old = s.pid
        res, err = s.step_to_python(src, "h.spy", [hidden])
        self.assertIsNone(err)
        self.assertIn("'hidden'", res.new_text)
        self.assertNotEqual(s.pid, old)
        self.assertEqual(s.restart_reasons[-1], "sys.path folders changed")
        self.assertTrue(wait_dead(old))

    def test_crash_recovery(self):
        self.write("crasher.py", '''
import os, sys
def text_editor(text, original_text, context):
    sys.stderr.write("about to crash\\n")
    sys.stderr.flush()
    os._exit(3)
def ast_editor(tree, line_map, context):
    return tree
''')
        path, src = self.script("c.spy", "syntax import crasher\nx = 1\n")
        s = self.session
        res, err = s.step_to_python(src, path)
        self.assertIsNone(res)
        self.assertEqual((err.step, err.stage), ("to python", "worker"))
        self.assertIn("exit code 3", err.text)
        self.assertIn("about to crash", err.text)
        self.assertIsNone(s.worker)              # the dead worker is dropped ...
        res, err = s.step_to_python(PIPE_SRC, "p.spy")     # ... and a new one starts
        self.assertIsNone(err)
        self.assertIn("__pipe__", res.new_text)

    def test_hang_times_out_and_recovers(self):
        self.write("sleeper.py", '''
import time
def text_editor(text, original_text, context):
    time.sleep(120)
    return text, None
def ast_editor(tree, line_map, context):
    return tree
''')
        path, src = self.script("s.spy", "syntax import sleeper\nx = 1\n")
        s = client.WorkerSession(timeout=2)
        self.addCleanup(s.close)
        cmp, err = s.step_ast(src, path)
        self.assertEqual((err.step, err.stage, err.exc_type), ("AST", "worker", "WorkerTimeout"))
        self.assertIn("did not answer", err.text)
        res, err = s.step_to_python(PIPE_SRC, "p.spy")
        self.assertIsNone(err)

    def test_close_leaves_no_process(self):
        s = self.session
        s.step_to_python(PIPE_SRC, "p.spy")
        pid = s.pid
        s.close()
        self.assertFalse(process_alive(pid))

    def test_hung_worker_is_killed(self):
        self.write("sleeper2.py", '''
import time
def text_editor(text, original_text, context):
    time.sleep(120)
    return text, None
def ast_editor(tree, line_map, context):
    return tree
''')
        path, src = self.script("s2.spy", "syntax import sleeper2\nx = 1\n")
        w = client.WorkerProcess([], self.tmp)
        self.addCleanup(w.kill)
        with self.assertRaises(client.WorkerTimeout):
            w.request("step1", 1.5, source=src, filename=path)
        self.assertTrue(wait_dead(w.pid))


DRIVER = r"""
import os, sys, time
sys.path.insert(0, %(src)r)
from syntax_import.idle import client
s = client.WorkerSession()
res, err = s.step_to_python(%(source)r, %(filename)r, %(paths)r)
cmp, err2 = s.step_ast(%(source)r, %(filename)r, %(paths)r)
name, spec, err3 = s.coloring(%(source)r, %(filename)r, %(paths)r, ["KEYWORD"])
print("RESULT", res is not None and err is None and err2 is None and err3 is None, flush=True)
print("IMPORTED", any(m == "hidden_syntax" for m in sys.modules), flush=True)
print("PID", s.pid, flush=True)
if %(hang)r:
    time.sleep(120)       # killed by the test
"""


class ProcessBoundaryTests(TempModulesMixin):
    def run_driver(self, hang):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", VERSIONED.replace("VERSION", "hidden"))
        code = DRIVER % {"src": model.package_root(),
                         "source": "syntax import hidden_syntax\nx = word\n", "filename": "h.spy",
                         "paths": [hidden], "hang": hang}
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", env=env)

    def read_lines(self, proc, n):
        lines = {}
        while len(lines) < n:
            line = proc.stdout.readline()
            if not line:
                break
            key, _, value = line.strip().partition(" ")
            lines[key] = value
        return lines

    def test_gui_side_never_imports_syntax_modules(self):
        proc = self.run_driver(hang=False)
        out, errs = proc.communicate(timeout=120)
        lines = dict(l.partition(" ")[::2] for l in out.splitlines() if l)
        self.assertEqual(lines.get("RESULT"), "True", errs)
        self.assertEqual(lines.get("IMPORTED"), "False")
        self.assertTrue(wait_dead(int(lines["PID"])))      # the driver exited: its worker too

    def test_no_orphan_when_the_editor_is_killed(self):
        proc = self.run_driver(hang=True)
        try:
            lines = self.read_lines(proc, 3)
            self.assertEqual(lines.get("RESULT"), "True")
            pid = int(lines["PID"])
            self.assertTrue(process_alive(pid))
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        self.assertTrue(wait_dead(pid), "worker %s outlived the killed editor" % pid)


if __name__ == "__main__":
    unittest.main()
