"""The startup config <name>_syntax_prepare.json (syntax_import.prepare): parsing, relative and
command paths, the cache and its invalidation, the run entries, the error cases; the CLI, run_file,
the editor's worker and the editor's locked sys.path entries; and the sys.path_hooks import hook."""

import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest

from . import _bootstrap
from .helpers import TempModulesMixin, new_window, offscreen

PY = sys.executable


def py_cmd(code):
    """A shell command that runs `code` (no double quotes, no % or $ in it) with this interpreter."""
    return '"%s" -c "%s"' % (PY, code)


def run_cli(*args, cwd=None):
    env = _bootstrap.subprocess_env(PYTHONIOENCODING="utf-8")
    return subprocess.run([PY, "-m", "syntax_import", "--no-color", *args], capture_output=True,
                          text=True, encoding="utf-8", env=env, cwd=cwd)


VERSIONED = '''
def text_editor(text, original_text, context):
    return text.replace("word", repr("VERSION")), None

def ast_editor(tree, line_map, context):
    return tree
'''


class PrepareMixin(TempModulesMixin):
    def setUp(self):
        super().setUp()
        from syntax_import import prepare
        self.prepare = prepare
        prepare.clear_cache()
        self._saved_path = list(sys.path)

    def tearDown(self):
        sys.path[:] = self._saved_path
        self.prepare.clear_cache()
        super().tearDown()

    def config(self, data, name="main.spy", raw=None):
        """Write the config of `name` (and `name` itself if missing); return the JSON file."""
        script = os.path.join(self.tmp, name)
        if not os.path.exists(script):
            self.write(name, "x = 1\n")
        path = self.prepare.config_path_for(script)
        with open(path, "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(data))
        return path

    def folder(self, rel):
        path = os.path.join(self.tmp, rel)
        os.makedirs(path, exist_ok=True)
        return os.path.normpath(os.path.abspath(path))


class ParseTests(PrepareMixin):
    def test_name_and_lookup(self):
        p = self.prepare
        self.assertEqual(os.path.basename(p.config_path_for("/x/demo.spy")), "demo_syntax_prepare.json")
        self.assertEqual(os.path.basename(p.config_path_for("/x/a.b.spy")), "a.b_syntax_prepare.json")
        script = os.path.join(self.tmp, "main.spy")
        self.assertIsNone(p.find_config(script))
        self.assertIsNone(p.find_config("<untitled>"))
        self.assertIsNone(p.apply(script))                       # no config: nothing happens
        json_file = self.config({})
        self.assertEqual(p.find_config(script), json_file)

    def test_valid_config(self):
        json_file = self.config({"paths": ["lib", "$(x)/y"], "run": [{"module": "a.b", "func": "C.d"}]})
        cfg = self.prepare.load_config(json_file)
        self.assertEqual(cfg.file, json_file)
        self.assertEqual(cfg.paths, ["lib", "$(x)/y"])
        self.assertEqual([(e.module, e.func, e.label) for e in cfg.run], [("a.b", "C.d", "run[0]")])
        cfg = self.prepare.load_config(self.config({}))           # both keys are optional
        self.assertEqual((cfg.paths, cfg.run), ([], []))
        with open(json_file, "wb") as f:                           # a UTF-8 BOM is fine
            f.write(b"\xef\xbb\xbf" + json.dumps({"paths": ["\u00e9"]}).encode("utf-8"))
        self.assertEqual(self.prepare.load_config(json_file).paths, ["\u00e9"])

    def test_errors_name_the_file_and_the_entry(self):
        cases = [
            (None, "{not json", None, "invalid JSON"),
            (None, '{"paths": [], "paths": []}', None, "duplicate key"),
            ([1, 2], None, None, "must be a JSON object, not array"),
            ({"path": []}, None, "path", "unknown key 'path'"),
            ({"paths": "lib"}, None, "paths", "array of strings, not string"),
            ({"paths": ["ok", 3]}, None, "paths[1]", "must be a string, not number"),
            ({"paths": [" "]}, None, "paths[0]", "must not be empty"),
            ({"run": {}}, None, "run", "array of objects, not object"),
            ({"run": ["m.f"]}, None, "run[0]", "not string"),
            ({"run": [{"module": "m"}]}, None, "run[0]", "'func' is missing"),
            ({"run": [{"module": "m", "func": "f", "args": []}]}, None, "run[0]", "unknown key 'args'"),
            ({"run": [{"module": "m", "func": 1}]}, None, "run[0].func", "must be a string, not number"),
            ({"run": [{"module": "m", "func": "a..b"}]}, None, "run[0].func", "not a dotted name"),
            ({"run": [{"module": "m-x", "func": "f"}]}, None, "run[0].module", "not a dotted name"),
        ]
        for data, raw, entry, text in cases:
            with self.subTest(data=data, raw=raw):
                json_file = self.config(data, raw=raw)
                with self.assertRaises(self.prepare.PrepareError) as cm:
                    self.prepare.load_config(json_file)
                exc = cm.exception
                self.assertEqual(exc.entry, entry)
                self.assertEqual(exc.stage, "config")
                self.assertIn(text, exc.message)
                self.assertIn(json_file, str(exc))
                self.assertIn(json_file, exc.report())


class PathTests(PrepareMixin):
    def resolve(self, items, **kw):
        return self.prepare.resolve_paths(self.prepare.load_config(self.config({"paths": items})), **kw)

    def test_relative_paths_are_relative_to_the_json_folder(self):
        lib = self.folder("lib")
        other = self.folder("other")
        old = os.getcwd()
        os.chdir(other)                                   # not the current directory
        try:
            got = self.resolve(["lib", "./lib/../other", lib, "sub/../lib"])
        finally:
            os.chdir(old)
        self.assertEqual(got, [lib, other])               # normalised, absolute, duplicates dropped

    def test_command_base(self):
        sub = self.folder("from_cmd")
        self.folder("from_cmd/deeper")
        got = self.resolve(["$(%s)" % py_cmd("print('from_cmd')"),
                            "$(%s)/deeper" % py_cmd("print();print('  from_cmd  ');print('ignored')"),
                            "$(%s)" % py_cmd("import os;print(os.getcwd())")])
        # getcwd() reports the real path: on macOS /var is a symlink to /private/var, and on Windows
        # TEMP may be an 8.3 short name, so compare the real paths
        real = lambda p: os.path.normcase(os.path.realpath(p))
        self.assertEqual([real(p) for p in got],
                         [real(p) for p in (sub, os.path.join(sub, "deeper"), self.folder("."))])

    def test_escaped_dollar_is_literal(self):
        base = self.folder(".")
        got = self.resolve(["$$(not a command)", "a$(b)"])
        self.assertEqual(got, [os.path.join(base, "$(not a command)"), os.path.join(base, "a$(b)")])

    def test_split_command(self):
        split = self.prepare.split_command
        self.assertEqual(split("$(echo (a))/x"), ("echo (a)", "/x"))
        self.assertEqual(split('$(echo ")")'), ('echo ")"', ""))
        self.assertEqual(split("plain"), (None, "plain"))
        self.assertEqual(split("$$(x)"), (None, "$(x)"))

    def test_command_errors(self):
        cases = [
            ("$(%s)" % py_cmd("import sys;sys.stderr.write('no such tool');sys.exit(3)"), "exit code 3", "no such tool"),
            ("$(%s)" % py_cmd("pass"), "printed nothing", ""),
            ("$(%s" % py_cmd("print(1)"), "without its closing parenthesis", ""),
            ("$()", "empty command", ""),
            ("$(%s)lib" % py_cmd("print(1)"), "only a path starting with /", ""),
        ]
        for item, text, details in cases:
            with self.subTest(item=item):
                with self.assertRaises(self.prepare.PrepareError) as cm:
                    self.resolve(["ok", item])
                exc = cm.exception
                self.assertEqual((exc.entry, exc.stage), ("paths[1]", "paths"))
                self.assertIn(text, exc.message)
                self.assertIn(details, exc.details)
                self.assertIn("main_syntax_prepare.json", str(exc))

    def test_command_timeout(self):
        start = time.monotonic()
        with self.assertRaises(self.prepare.PrepareError) as cm:
            self.resolve(["$(%s)" % py_cmd("import time;time.sleep(30)")], timeout=1)
        self.assertIn("did not finish within 1 s", cm.exception.message)
        self.assertLess(time.monotonic() - start, 20)       # the command was stopped

    def test_cache_and_invalidation(self):
        counter = os.path.join(self.tmp, "count.txt")
        item = "$(%s)" % py_cmd("open('count.txt','a').write('x');print('.')")
        json_file = self.config({"paths": [item]})

        def runs():
            with open(counter) as f:
                return len(f.read())

        cfg = self.prepare.load_config(json_file)
        self.prepare.resolve_paths(cfg)
        self.prepare.resolve_paths(cfg)
        self.assertEqual(runs(), 1)                         # cached
        self.prepare.clear_cache()
        self.prepare.resolve_paths(cfg)
        self.assertEqual(runs(), 2)                         # clear_cache: computed again
        with open(json_file, "w") as f:                     # a changed file (size and mtime)
            json.dump({"paths": [item]}, f, indent=2)
        self.prepare.resolve_paths(self.prepare.load_config(json_file))
        self.assertEqual(runs(), 3)
        self.prepare.resolve_paths(self.prepare.load_config(json_file))
        self.assertEqual(runs(), 3)

    def test_failures_are_not_cached(self):
        item = "$(%s)" % py_cmd("import os,sys;os.path.exists('ok.flag') or sys.exit(1);print('.')")
        cfg = self.prepare.load_config(self.config({"paths": [item]}))
        with self.assertRaises(self.prepare.PrepareError):
            self.prepare.resolve_paths(cfg)
        open(os.path.join(self.tmp, "ok.flag"), "w").close()
        self.assertEqual(self.prepare.resolve_paths(cfg), [self.folder(".")])

    def test_insert_front(self):
        a, b = self.folder("a"), self.folder("b")
        target = ["x", b, "y", a + os.sep]
        self.prepare.insert_front([a, b], target)
        self.assertEqual(target, [a, b, "x", "y"])


RUN_MODULE = """
calls = []

class Outer:
    class Inner:
        @staticmethod
        def go():
            calls.append("Outer.Inner.go")

def first():
    calls.append("first")

value = 42

def boom():
    raise ValueError("bad setup")
"""


class RunTests(PrepareMixin):
    def apply(self, run, paths=()):
        self.config({"paths": list(paths), "run": run})
        return self.prepare.apply(os.path.join(self.tmp, "main.spy"))

    def test_entries_run_in_order_with_dotted_names(self):
        self.write("lib/setupmod.py", RUN_MODULE)
        cfg = self.apply([{"module": "setupmod", "func": "first"},
                          {"module": "setupmod", "func": "Outer.Inner.go"}], ["lib"])
        import setupmod  # type: ignore
        self.assertEqual(setupmod.calls, ["first", "Outer.Inner.go"])
        self.assertEqual(sys.path[0], self.folder("lib"))          # the paths were applied first
        self.assertEqual(len(cfg.run), 2)

    def test_run_errors(self):
        self.write("lib/setupmod.py", RUN_MODULE)
        self.write("lib/brokenmod.py", "raise RuntimeError('broken at import')\n")
        cases = [
            ({"module": "no_such_module_xyz", "func": "f"}, "module 'no_such_module_xyz' not found", ""),
            ({"module": "brokenmod", "func": "f"}, "importing module 'brokenmod' failed: RuntimeError", "broken at import"),
            ({"module": "setupmod", "func": "Outer.Missing.go"}, "setupmod.Outer has no attribute 'Missing'", ""),
            ({"module": "setupmod", "func": "value"}, "setupmod.value is not callable (it is a int)", ""),
            ({"module": "setupmod", "func": "boom"}, "setupmod.boom() raised ValueError: bad setup", "Traceback"),
        ]
        for entry, text, details in cases:
            with self.subTest(entry=entry):
                with self.assertRaises(self.prepare.PrepareError) as cm:
                    self.apply([{"module": "setupmod", "func": "first"}, entry], ["lib"])
                exc = cm.exception
                self.assertEqual(exc.stage, "run")
                self.assertTrue(exc.entry.startswith("run[1] (module %r, func %r)" % (entry["module"], entry["func"])),
                                exc.entry)
                self.assertIn(text, exc.message)
                self.assertIn(details, exc.details)
                self.assertIn("main_syntax_prepare.json", exc.report())


class SysPathLockTests(PrepareMixin):
    def test_locked_entries(self):
        from syntax_import.idle import model
        a, b, c = self.folder("a"), self.folder("b"), self.folder("c")
        entries = model.SysPathEntries([c, b])
        dropped = entries.set_locked([a, b, a + os.sep])
        self.assertEqual(dropped, [b])                          # now a locked folder
        self.assertEqual((entries.locked, entries.entries, entries.all_entries), ([a, b], [c], [a, b, c]))
        self.assertFalse(entries.add(a))
        self.assertFalse(entries.add(b))
        self.assertTrue(entries.is_locked(a + os.sep))
        d = self.folder("d")
        self.assertTrue(entries.add(d))
        self.assertEqual(entries.move(1, -5), 0)                # only among the user's entries
        self.assertEqual(entries.all_entries, [a, b, d, c])
        entries.remove(a)                                       # a locked entry stays
        self.assertEqual(entries.remove_at(1), c)
        self.assertEqual(entries.all_entries, [a, b, d])
        entries.set_locked([])
        self.assertEqual(list(entries), [d])


class CliAndRunFileTests(PrepareMixin):
    SCRIPT = "syntax import syntax_import.examples.pipe\nimport helper\n[helper.STATE, helper.VALUE] |> print\n"
    HELPER = ("STATE = 'raw'\nVALUE = 1\n\nclass Setup:\n    @staticmethod\n    def run():\n"
              "        global STATE\n        STATE = 'prepared'\n")

    def make(self, run=None):
        self.write("app/main.spy", self.SCRIPT)
        self.write("libs/helper.py", self.HELPER)
        self.write("app/helper.py", "STATE = 'shadowed'\nVALUE = 2\n")    # the script's folder comes after
        data = {"paths": ["../libs"], "run": run if run is not None else [{"module": "helper", "func": "Setup.run"}]}
        with open(os.path.join(self.tmp, "app", "main_syntax_prepare.json"), "w") as f:
            json.dump(data, f)
        return os.path.join(self.tmp, "app", "main.spy")

    def test_cli_applies_the_config(self):
        script = self.make()
        r = run_cli(script)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("['prepared', 1]", r.stdout)
        r = run_cli("--no-prepare", script)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("['shadowed', 2]", r.stdout)

    def test_cli_reports_config_errors(self):
        script = self.make([{"module": "helper", "func": "Setup.nope"}])
        r = run_cli(script)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Startup config error (run)", r.stderr)
        self.assertIn("main_syntax_prepare.json", r.stderr)
        self.assertIn("run[0] (module 'helper', func 'Setup.nope')", r.stderr)
        self.assertIn("helper.Setup has no attribute 'nope'", r.stderr)

    def test_example(self):
        import syntax_import.examples as ex
        r = run_cli(os.path.join(os.path.dirname(ex.__file__), "hello_prepare.spy"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("hello from the startup config", r.stdout)

    def test_run_file(self):
        import syntax_import
        script = self.make()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            syntax_import.run_file(script, prepare=True)
        self.assertIn("['prepared', 1]", out.getvalue())

    def test_importing_a_module_does_not_apply_its_config(self):
        import syntax_import
        self.write("plainmod.spy", "syntax import syntax_import.examples.unless\nflag = 1\n")
        with open(os.path.join(self.tmp, "plainmod_syntax_prepare.json"), "w") as f:
            json.dump({"run": [{"module": "no_such_module_xyz", "func": "f"}]}, f)
        syntax_import.install_import_hook()
        try:
            import plainmod  # type: ignore
        finally:
            syntax_import.uninstall_import_hook()
        self.assertEqual(plainmod.flag, 1)


class PathHookTests(TempModulesMixin):
    def setUp(self):
        super().setUp()
        import syntax_import
        self.si = syntax_import
        self.si.uninstall_import_hook()

    def tearDown(self):
        self.si.uninstall_import_hook()
        super().tearDown()

    @staticmethod
    def our_hooks():
        return [h for h in sys.path_hooks if getattr(h, "_syntax_import_hook", False)]

    def test_installed_in_path_hooks_not_meta_path(self):
        from syntax_import.importer import SyntaxImportFinder
        finder = self.si.install_import_hook()
        self.assertIs(self.si.install_import_hook(), finder)             # idempotent
        self.assertEqual(len(self.our_hooks()), 1)
        self.assertIs(sys.path_hooks[0], self.our_hooks()[0])
        self.assertFalse(any(isinstance(f, SyntaxImportFinder) for f in sys.meta_path))
        self.si.uninstall_import_hook()
        self.si.uninstall_import_hook()                                  # idempotent too
        self.assertEqual(self.our_hooks(), [])

    def test_import_from_a_temp_dir_and_uninstall(self):
        from syntax_import.importer import SyntaxFileFinder, SyntaxImportLoader
        self.write("phook_mod.spy", "syntax import syntax_import.examples.pipe\nvalue = [1, 2, 3] |> sum\n")
        with self.assertRaises(ImportError):
            import phook_mod  # type: ignore   # noqa: F401
        self.si.install_import_hook()                       # the cached plain FileFinder is dropped
        import phook_mod  # type: ignore
        self.assertEqual(phook_mod.value, 6)
        self.assertIsInstance(phook_mod.__spec__.loader, SyntaxImportLoader)
        self.assertIsInstance(sys.path_importer_cache[self.tmp], SyntaxFileFinder)
        self.si.uninstall_import_hook()
        self.assertNotIsInstance(sys.path_importer_cache.get(self.tmp), SyntaxFileFinder)
        self.write("phook_other.spy", "x = 1\n")
        with self.assertRaises(ImportError):
            import phook_other  # type: ignore   # noqa: F401

    def test_precedence_like_before(self):
        first = os.path.join(self.tmp, "first")
        os.makedirs(first)
        sys.path.insert(0, first)
        try:
            self.write("same_dir.py", "kind = 'py'\n")
            self.write("same_dir.spy", "kind = 'spy'\n")
            self.write("first/earlier.spy", "kind = 'spy'\n")
            self.write("earlier.py", "kind = 'py'\n")
            self.write("pkg_vs_mod/__init__.spy", "kind = 'spy package'\n")
            self.write("pkg_vs_mod.py", "kind = 'py'\n")
            self.write("spy_pkg/__init__.spy", "kind = 'spy package'\n")
            self.write("spy_pkg/inner.spy", "from . import kind as parent\nkind = 'spy submodule'\n")
            self.write("ns_only/part.spy", "kind = 'spy in a namespace package'\n")
            self.si.install_import_hook()
            import same_dir, earlier, pkg_vs_mod, spy_pkg.inner, ns_only.part  # type: ignore
            self.assertEqual(same_dir.kind, "py")             # .py wins in the same folder
            self.assertEqual(earlier.kind, "spy")             # sys.path order across folders
            self.assertEqual(pkg_vs_mod.kind, "py")           # as before: pkg/__init__.spy does not hide pkg.py
            self.assertEqual((spy_pkg.inner.parent, spy_pkg.inner.kind), ("spy package", "spy submodule"))
            self.assertEqual(ns_only.part.kind, "spy in a namespace package")
        finally:
            sys.path.remove(first)

    def test_delegation_and_injected_variables(self):
        self.write("combo_mod.spy", "syntax import syntax_import.examples.combo\n"
                                    "def f(xs):\n    unless xs:\n        return None\n    return xs |> sum\n")
        self.write("vars_mod.spy", "syntax import syntax_import.examples.pipe\ny = [1] |> len\n"
                                   "seen = __syntax_import_variables__\n")
        self.si.install_import_hook()
        import combo_mod, vars_mod  # type: ignore
        self.assertEqual((combo_mod.f([1, 2]), combo_mod.f([])), (3, None))
        self.assertIn("syntax_import.examples.pipe", vars_mod.seen)

    def test_other_extension(self):
        self.write("other_ext.xpy", "syntax import syntax_import.examples.unless\nv = 1\nunless v:\n    v = 2\n")
        self.write("not_this.spy", "v = 1\n")
        self.si.install_import_hook((".xpy",))
        import other_ext  # type: ignore
        self.assertEqual(other_ext.v, 1)
        with self.assertRaises(ImportError):
            import not_this  # type: ignore   # noqa: F401


class WorkerPrepareTests(PrepareMixin):
    """The editor's worker: the config's paths come first, its run entries are called in the worker."""

    def setUp(self):
        super().setUp()
        from syntax_import.idle import client
        self.session = client.WorkerSession()

    def tearDown(self):
        self.session.close()
        super().tearDown()

    def setup_files(self, run=None, paths=("synlib",)):
        self.write("synlib/hidden_syntax.py", VERSIONED.replace("VERSION", "from the config folder"))
        self.write("synlib/marker.py", "import os\ndef mark():\n    os.environ['SI_MARK'] = 'set'\n")
        self.write("main.spy", "syntax import hidden_syntax\nx = word\n")
        json_file = self.config({"paths": list(paths),
                                 "run": run if run is not None else [{"module": "marker", "func": "mark"}]})
        return os.path.join(self.tmp, "main.spy"), json_file

    def test_config_paths_reach_the_worker(self):
        script, _ = self.setup_files()
        res, err = self.session.step_to_python("syntax import hidden_syntax\nx = word\n", script)
        self.assertIsNone(err)
        self.assertIn("'from the config folder'", res.new_text)
        resp = self.session.worker.request("ping")
        self.assertEqual(resp["front"][0], self.folder("synlib"))
        self.assertIsNone(resp["startup_error"])

    def test_run_error_is_a_startup_config_error(self):
        script, json_file = self.setup_files([{"module": "marker", "func": "nope"}])
        src = "syntax import hidden_syntax\nx = word\n"
        for step in (self.session.step_to_python, self.session.step_ast):
            res, err = step(src, script)
            self.assertIsNone(res)
            self.assertTrue(err.is_startup_error)
            self.assertEqual(err.stage, "run")
            self.assertIn("marker has no attribute 'nope'", err.text)
            self.assertIn(json_file, err.text)
        _, spec, message = self.session.coloring(src, script)
        self.assertIn("startup config", message)

    def test_bad_config_starts_no_worker_and_change_restarts(self):
        script, json_file = self.setup_files()
        src = "syntax import hidden_syntax\nx = word\n"
        with open(json_file, "w") as f:
            f.write("{broken")
        res, err = self.session.step_to_python(src, script)
        self.assertEqual((res, err.step, err.stage), (None, "startup config", "config"))
        self.assertIsNone(self.session.worker)
        with open(json_file, "w") as f:
            json.dump({"paths": ["synlib"]}, f)
        res, err = self.session.step_to_python(src, script)
        self.assertIsNone(err)
        pid = self.session.pid
        with open(json_file, "w") as f:
            json.dump({"paths": ["synlib", "."]}, f)
        res, err = self.session.step_to_python(src, script)
        self.assertIsNone(err)
        self.assertNotEqual(self.session.pid, pid)
        self.assertEqual(self.session.restart_reasons[-1], "the startup config changed")

    def test_clear_cache_computes_the_paths_again(self):
        self.setup_files()
        item = "$(%s)" % py_cmd("open('count.txt','a').write('x');print('synlib')")
        json_file = self.config({"paths": [item]})
        script = os.path.join(self.tmp, "main.spy")
        src = "syntax import hidden_syntax\nx = word\n"
        self.assertIsNone(self.session.step_to_python(src, script)[1])
        self.assertIsNone(self.session.step_ast(src, script)[1])
        count = os.path.join(self.tmp, "count.txt")
        with open(count) as f:
            self.assertEqual(f.read(), "x")
        self.session.clear(script, ())
        with open(count) as f:
            self.assertEqual(f.read(), "xx")
        self.assertEqual(self.session.prepare_state(script).paths, (self.folder("synlib"),))
        self.assertTrue(json_file)


class GuiPrepareSysPathTest(PrepareMixin):
    """The config's folders are locked at the top of the sys.path tab."""

    def setUp(self):
        super().setUp()
        try:
            self.root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry(offscreen("1000x700"))
        self.write("lib_a/hidden_syntax.py", VERSIONED.replace("VERSION", "locked"))
        self.folder("lib_b")
        self.write("main.spy", "syntax import hidden_syntax\nx = word\n")
        self.json_file = self.config({"paths": ["lib_a", "lib_b"]})
        from syntax_import.idle.app import IdleApp, LOCKED_PREFIX
        self.prefix = LOCKED_PREFIX
        self.app = IdleApp(self.root, os.path.join(self.tmp, "main.spy"))
        self.root.update()

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def items(self):
        return list(self.app.path_list.get(0, "end"))

    def select(self, index):
        lb = self.app.path_list
        lb.selection_clear(0, "end")
        lb.selection_set(index)
        self.app._update_path_buttons()

    def disabled(self, button):
        return button.instate(["disabled"])

    def test_locked_entries_stay_on_top(self):
        app = self.app
        a, b = self.folder("lib_a"), self.folder("lib_b")
        self.assertEqual(self.items(), [self.prefix + a, self.prefix + b])
        self.assertEqual(app.sys_path.locked, [a, b])
        self.select(0)
        for button in (app.path_remove_button, app.path_up_button, app.path_down_button):
            self.assertTrue(self.disabled(button))
        app.remove_sys_path()
        app.move_sys_path(1)
        self.assertEqual(self.items(), [self.prefix + a, self.prefix + b])
        app.add_sys_path_folder(a)                                   # no duplicate of a locked folder
        self.assertEqual(len(self.items()), 2)
        self.assertIn("startup config", app.status_var.get())
        c, d = self.folder("user_c"), self.folder("user_d")
        app.add_sys_path_folder(c)
        app.add_sys_path_folder(d)
        self.assertEqual(self.items()[2:], [c, d])                   # user folders come after
        self.select(2)
        self.assertTrue(self.disabled(app.path_up_button))           # nothing moves above the locked ones
        self.assertFalse(self.disabled(app.path_remove_button))
        app.move_sys_path(-1)
        self.assertEqual(self.items()[2:], [c, d])
        self.select(3)
        app.move_sys_path(-1)
        self.assertEqual(self.items()[2:], [d, c])
        self.assertEqual(app.path_list.curselection(), (2,))
        self.select(3)
        app.remove_sys_path()
        self.assertEqual(app.sys_path.entries, [d])
        self.assertEqual(app.sys_path.all_entries, [a, b, d])

    def test_steps_use_the_locked_folders_and_report_config_errors(self):
        app = self.app
        res = app.step_to_python()
        self.assertIsNotNone(res)
        self.assertIn("'locked'", app.tp_text.get("1.0", "end"))
        with open(self.json_file, "w") as f:
            json.dump({"paths": ["lib_a"], "run": [{"module": "hidden_syntax", "func": "nothing_here"}]}, f)
        self.assertIsNone(app.step_to_python())
        self.assertTrue(app.current_error.is_startup_error)
        self.assertIn("Startup config error (run)", app.error_title.cget("text"))
        self.assertIn("startup config failed", app.status_var.get())
        self.assertIn("nothing_here", app.error_text.get("1.0", "end"))
        self.assertEqual(self.items(), [self.prefix + self.folder("lib_a")])
        with open(self.json_file, "w") as f:
            f.write("[]")
        self.assertIsNone(app.step_ast())
        self.assertEqual(app.current_error.stage, "config")
        self.assertEqual(self.items(), [])                           # no locked folders after an error
        os.remove(self.json_file)
        app.clear_cache()
        self.assertEqual(app.sys_path.locked, [])
        self.assertIsNone(app.step_to_python())                      # without lib_a: the module is missing
        self.assertFalse(app.current_error.is_startup_error)
        self.assertEqual(app.current_error.stage, "syntax module")


if __name__ == "__main__":
    unittest.main()
