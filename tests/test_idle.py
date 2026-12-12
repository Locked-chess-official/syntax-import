"""Tests of syntax_import.idle: the tkinter-free model, plus a GUI smoke test when Tk is usable."""

import ast
import importlib
import os
import subprocess
import sys
import types
import unittest

from syntax_import.examples import combo, pipe, unless
from syntax_import.idle import model

from . import _bootstrap
from .helpers import TempModulesMixin

def ast_of(source, filename="p.spy", extra_paths=(), include_attributes=False):
    """Step 2 on a freshly computed step 1 (run_ast_stage takes a ToPythonResult)."""
    return model.run_ast_stage(model.run_text_stage(source, filename, extra_paths),
                               include_attributes=include_attributes, extra_paths=extra_paths)


PIPE_SRC = "syntax import syntax_import.examples.pipe\nx = [3, 1, 2]\ny = x\n    |> sorted\n    |> list\nz = y |> len\n"

# a syntax module living in a folder that is NOT on sys.path (found only through extra paths)
HIDDEN = '''
def text_editor(text, original_text, context):
    return text.replace("hello!", "greeting = 'hello'"), None

def ast_editor(tree, line_map, context):
    import ast
    tree.body.insert(0, ast.parse("added = True").body[0])
    return tree

def colorize_pattern(patterns, tags):
    patterns.append(r"(?P<HELLO>hello!)")
'''


class SysPathTests(TempModulesMixin):
    def test_entries_are_existing_folders_deduplicated(self):
        entries = model.SysPathEntries()
        self.assertTrue(entries.add(self.tmp))
        self.assertFalse(entries.add(self.tmp + os.sep))
        with self.assertRaises(ValueError):
            entries.add(os.path.join(self.tmp, "missing"))
        with self.assertRaises(ValueError):
            entries.add(self.write("f.txt", "x"))
        other = os.path.join(self.tmp, "sub")
        os.makedirs(other)
        entries.add(other)
        self.assertEqual(entries.move(1, -1), 0)
        self.assertEqual(entries.entries, [other, os.path.normpath(self.tmp)])
        entries.remove(other)
        self.assertEqual(len(entries), 1)

    def test_import_environment_is_temporary(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        before = list(sys.path)
        with model.import_environment([hidden]):
            import hidden_syntax  # type: ignore  # noqa: F401
            self.assertIn("hidden_syntax", sys.modules)
        self.assertEqual(sys.path, before)
        self.assertNotIn("hidden_syntax", sys.modules)   # re-imported fresh by the next step


class ToPythonTests(TempModulesMixin):
    def test_pipe(self):
        res = model.run_text_stage(PIPE_SRC, "p.spy")
        self.assertEqual(res.module_name, "syntax_import.examples.pipe")
        self.assertIn("y = x | __pipe__ | sorted | __pipe__ | list", res.new_text)
        self.assertIsNone(res.parse_error)
        rows = dict(res.mapping_rows())
        self.assertEqual(rows[3], 3)
        self.assertEqual(rows[4], 6)       # two continuation lines were joined onto line 3
        self.assertEqual(res.context["syntax_import.examples.pipe"]["marker"], "__pipe__")

    def test_plain_python(self):
        res = model.run_text_stage("x = 1\n", "p.py")
        self.assertIsNone(res.directive)
        self.assertEqual(res.new_text, "x = 1\n")

    def test_errors_point_at_the_source(self):
        with self.assertRaises(SyntaxError) as cm:
            model.run_text_stage("syntax import syntax_import.examples.unless\nunless x\n    pass\n", "u.spy")
        self.assertEqual((cm.exception.filename, cm.exception.lineno), ("u.spy", 2))

    def test_parse_error_of_produced_code_is_reported(self):
        self.write("broken_out.py", '''
def text_editor(text, original_text, context):
    return text + "def (:\\n", None
def ast_editor(tree, line_map, context):
    return tree
''')
        res = model.run_text_stage("syntax import broken_out\nx = 1\n", "b.spy")
        self.assertIsNotNone(res.parse_error)
        self.assertEqual(res.parse_error.lineno, 3)
        self.assertIsNotNone(res.mapped_parse_error)

    def test_extra_sys_path_is_needed_to_find_the_module(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        src = "syntax import hidden_syntax\nhello!\n"
        with self.assertRaises(ImportError):
            model.run_text_stage(src, "h.spy")
        res = model.run_text_stage(src, "h.spy", [hidden])
        self.assertIn("greeting = 'hello'", res.new_text)

    def test_folder_of_the_file_is_searched(self):
        self.write("proj/local_syntax.py", HIDDEN)
        path = self.write("proj/main.spy", "syntax import local_syntax\nhello!\n")
        res = model.run_text_stage(self.read(path), path)
        self.assertIn("greeting", res.new_text)


class AstStageTests(TempModulesMixin):
    def test_pipe_changes_the_tree(self):
        cmp = ast_of(PIPE_SRC, "p.spy")
        self.assertTrue(cmp.changed)
        self.assertEqual(ast.dump(cmp.before), ast.dump(ast.parse(cmp.to_python.new_text)))
        self.assertIn("__pipe__", cmp.before_dump)
        self.assertNotIn("__pipe__", cmp.after_dump)
        self.assertTrue(cmp.marks_before and cmp.marks_after)
        self.assertNotIn("lineno", cmp.before_dump)
        with_attrs = ast_of(PIPE_SRC, "p.spy", include_attributes=True)
        self.assertIn("lineno", with_attrs.after_dump)

    def test_unless_leaves_the_tree_unchanged(self):
        cmp = ast_of("syntax import syntax_import.examples.unless\nunless 0:\n    a = 1\n", "u.spy")
        self.assertFalse(cmp.changed)
        self.assertEqual(cmp.before_dump, cmp.after_dump)

    def test_hidden_module_with_extra_path(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        cmp = ast_of("syntax import hidden_syntax\nhello!\n", "h.spy", [hidden])
        self.assertIn("added", cmp.after_dump)
        self.assertTrue(cmp.changed)
        self.assertIn("added", set(cmp.marks_after.values()))

    def test_diff_marks(self):
        a, b, hunks = model.diff_marks(["x", "y", "z"], ["x", "Y", "z", "w"])
        self.assertEqual(a, {2: "changed"})
        self.assertEqual(b, {2: "changed", 4: "added"})
        self.assertEqual(hunks, [(2, 2), (4, 4)])


class ColorizeTests(TempModulesMixin):
    def test_examples_provide_colorize_pattern(self):
        for mod in (pipe, unless, combo):
            self.assertTrue(callable(mod.colorize_pattern), mod.__name__)

    def test_collect_and_build(self):
        spec = model.collect_colorize_patterns([combo])
        self.assertEqual(spec.sources, ["syntax_import.examples.combo"])
        self.assertEqual(spec.tags["PIPE_OPERATOR"], "SYNTAX_EXT")
        self.assertEqual(spec.tags["UNLESS_KEYWORD"], "KEYWORD")
        prog, group_to_tag = model.build_colorizer_prog(spec)
        text = "syntax import m\nunless a |> f:\n    unless = 1\ns = 'a |> b'\ndef g(): pass\n"
        found = [(group_to_tag.get(k, k), v) for m in prog.finditer(text)
                 for k, v in m.groupdict().items() if v and k != "SYNC"]
        self.assertEqual(found[:4], [("KEYWORD", "syntax"), ("KEYWORD", "import"), ("KEYWORD", "unless"),
                                     ("SYNTAX_EXT", "|>")])
        self.assertIn(("STRING", "'a |> b'"), found)        # not colored inside strings
        self.assertIn(("KEYWORD", "def"), found)            # plain Python coloring still applies
        self.assertEqual(sum(1 for t in found if t[1] == "unless"), 1)   # 'unless = 1' is a name

    def test_modules_without_or_with_broken_hooks(self):
        def broken(patterns, tags):
            raise RuntimeError("boom")

        def bad(patterns, tags):
            patterns.extend(["(unclosed", "no_group", 42, r"(?P<OK>ok)"])

        Plain = types.ModuleType("plain")
        Broken = types.ModuleType("broken")
        Broken.colorize_pattern = broken
        Bad = types.ModuleType("bad")
        Bad.colorize_pattern = bad

        spec = model.collect_colorize_patterns([Plain, Broken, Bad])
        self.assertEqual(spec.skipped, ["plain"])
        self.assertEqual(spec.sources, ["bad"])
        self.assertEqual(len(spec.errors), 4)
        self.assertEqual(spec.tags["OK"], "OK")             # no tag entry: the group name is the tag

    def test_group_name_collisions_are_renamed(self):
        def hook(patterns, tags):
            patterns.append(r"(?P<KEYWORD>foo)|(?P<X>bar)(?P=X)")
            tags["X"] = "BUILTIN"

        A = types.ModuleType("a")
        B = types.ModuleType("b")
        A.colorize_pattern = B.colorize_pattern = hook

        spec = model.collect_colorize_patterns([A, B])
        self.assertEqual(spec.tags, {"SI_DIRECTIVE": "KEYWORD", "KEYWORD_2": "KEYWORD", "X": "BUILTIN",
                                     "KEYWORD_3": "KEYWORD", "X_2": "BUILTIN"})
        prog, _ = model.build_colorizer_prog(spec)    # the combined pattern compiles
        self.assertTrue(prog.search("barbar"))

    def test_modules_for_coloring(self):
        name, mods, err = model.syntax_modules_for_coloring("syntax import syntax_import.examples.pipe\n")
        self.assertEqual((name, [m.__name__ for m in mods], err), ("syntax_import.examples.pipe", [pipe.__name__], None))
        name, mods, err = model.syntax_modules_for_coloring("syntax import no_such_mod_xyz\n")
        self.assertEqual((name, mods), ("no_such_mod_xyz", []))
        self.assertIn("no_such_mod_xyz", err)
        self.assertEqual(model.syntax_modules_for_coloring("x = 1\n"), (None, [], None))


class RunTests(TempModulesMixin):
    def test_split_args(self):
        self.assertEqual(model.split_args('a "b c" d'), ["a", "b c", "d"])
        self.assertEqual(model.split_args(r"C:\dir\f.txt 'x y'", windows=True), [r"C:\dir\f.txt", "x y"])
        self.assertEqual(model.split_args(r"a\ b", windows=False), ["a b"])
        self.assertEqual(model.split_args(""), [])
        with self.assertRaises(ValueError):
            model.split_args('"unterminated')

    def test_build_run_command(self):
        cmd, env, cwd = model.build_run_command("dir/f.spy", ["x"], [self.tmp], python="py",
                                                base_env={"PYTHONPATH": "old"})
        self.assertEqual(cmd[:3], ["py", "-m", "syntax_import"])
        self.assertEqual(cmd[3:], ["--no-color", os.path.abspath("dir/f.spy"), "x"])
        self.assertEqual(env["PYTHONPATH"].split(os.pathsep),
                         [os.path.normpath(self.tmp), model.package_root(), "old"])
        self.assertEqual(cwd, os.path.abspath("dir"))
        cmd, env, _ = model.build_run_command("f.spy", base_env={"FORCE_COLOR": "1"})
        # default: output goes to the IDLE pane, so no colors and no FORCE_COLOR leaking in
        self.assertIn("--no-color", cmd)
        self.assertEqual((env["NO_COLOR"], env["PYTHON_COLORS"]), ("1", "0"))
        self.assertNotIn("FORCE_COLOR", env)
        cmd, env, _ = model.build_run_command("f.spy", color=True, base_env={})
        self.assertNotIn("--no-color", cmd)

    def test_run_with_argv_and_hidden_module(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        path = self.write("prog/main.spy", "syntax import hidden_syntax\nimport sys\nhello!\n"
                                           "print(greeting, added, sys.argv[1:])\n")
        cmd, env, cwd = model.build_run_command(path, model.split_args('a "b c"'), [hidden])
        r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "hello True ['a', 'b c']")


class OutputHelperTests(unittest.TestCase):
    def test_strip_ansi(self):
        self.assertEqual(model.strip_ansi("\x1b[1;35mTraceback\x1b[0m ok\x1b[91mE\x1b[39m!"), "Traceback okE!")
        self.assertEqual(model.strip_ansi("\x1b]0;title\x07text\x1b[2K"), "text")
        s = model.AnsiStripper()
        self.assertEqual(s.feed("plain \x1b[1;35mTrace"), "plain Trace")
        self.assertEqual(s.feed("back\x1b["), "back")                 # split escape held back
        self.assertEqual(s.feed("0m ok\x1b[91mE\x1b[39m!"), " okE!")
        self.assertEqual(s.flush(), "")
        s = model.AnsiStripper()
        self.assertEqual(s.feed("a\x1b"), "a")
        self.assertEqual(s.feed("plain"), "\x1bplain")                  # lone ESC then text: not an escape

    def test_traceback_location(self):
        self.assertEqual(model.parse_traceback_location('  File "C:\\a b\\x.spy", line 13, in <module>'),
                         ("C:\\a b\\x.spy", 13))
        self.assertIsNone(model.parse_traceback_location("IndexError: list index out of range"))


class GuiSmokeTest(TempModulesMixin):
    """Builds the window hidden (withdrawn), runs steps 1 and 2 and destroys it."""

    def test_window_builds(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception as exc:  # noqa: BLE001 - no tkinter / no display
            self.skipTest("Tk not available: %s" % exc)
        root.withdraw()
        try:
            from syntax_import.idle.app import IdleApp
            path = self.write("demo.spy", PIPE_SRC)
            app = IdleApp(root, path)
            root.update()
            self.assertIn("demo.spy", root.title())
            res = app.step_to_python()
            self.assertIn("__pipe__", app.tp_text.get("1.0", "end"))
            self.assertIsNotNone(res)
            cmp = app.step_ast()
            self.assertTrue(cmp.changed)
            root.update()
            self.assertTrue(app.text.tag_ranges("SYNTAX_EXT"))   # |> colored via colorize_pattern
            app.add_sys_path_folder(self.tmp)
            self.assertEqual(app.path_list.get(0, "end"), (os.path.normpath(self.tmp),))
        finally:
            try:
                app.text.edit_modified(False)
                app.destroy()
            except Exception:  # noqa: BLE001
                root.destroy()


class TransformErrorTests(TempModulesMixin):
    def test_text_editor_syntax_error(self):
        res, err = model.step_to_python("syntax import syntax_import.examples.unless\nunless x\n    pass\n", "u.spy")
        self.assertIsNone(res)
        self.assertEqual((err.step, err.stage, err.lineno), ("to python", "text_editor", 2))
        self.assertIn("Transformation error in step to python (text_editor)", err.text)
        self.assertIn("Location: u.spy, line 2", err.text)
        self.assertIn("SyntaxError: 'unless' statement is missing a colon ':'", err.text)
        self.assertNotIn("\x1b", err.text)

    def test_directive_error(self):
        res, err = model.step_to_python("x = 1\nsyntax import a\n", "d.spy")
        self.assertEqual((err.stage, err.lineno), ("directive", 2))
        self.assertIn("SyntaxError:", err.text)
        self.assertNotIn("DirectiveError", err.text)

    def test_missing_syntax_module(self):
        res, err = model.step_to_python("syntax import no_such_mod_xyz\n", "m.spy")
        self.assertEqual(err.stage, "syntax module")
        self.assertIsNone(err.lineno)
        self.assertIn("SyntaxModuleError", err.text)
        self.assertIn("Traceback (most recent call last)", err.text)
        self.assertNotIn("idle\\model.py\", line", err.text.replace("/", "\\"))   # GUI frames stripped
        self.assertNotIn("\x1b", err.text)

    def test_parse_error_of_produced_code_keeps_result(self):
        res, err = model.step_to_python("syntax import syntax_import.examples.pipe\nx = |> 1\n", "p.spy")
        self.assertIsNotNone(res)
        self.assertEqual((err.stage, err.lineno), ("ast.parse", 2))

    def test_ast_step_errors(self):
        self.write("bad_ast.py", '''
def text_editor(text, original_text, context):
    return text, None
def ast_editor(tree, line_map, context):
    raise SyntaxError("ast says no", (None, 2, 1, None))
''')
        cmp, err = model.step_ast("syntax import bad_ast\nx = 1\n", "a.spy")
        self.assertIsNone(cmp)
        self.assertEqual((err.step, err.stage, err.lineno), ("AST", "ast_editor", 2))
        cmp, err = model.step_ast("syntax import syntax_import.examples.unless\nunless x\n    pass\n", "u.spy")
        # a step-1 failure surfaced by step 2 keeps its step-1 label and its real stage
        self.assertEqual((err.step, err.stage), ("to python", "text_editor"))
        self.assertIn("Transformation error in step to python (text_editor)", err.text)

    def test_success_has_no_error(self):
        res, err = model.step_to_python(PIPE_SRC, "p.spy")
        self.assertIsNone(err)
        self.assertIsNotNone(res)
        cmp, err = model.step_ast(PIPE_SRC, "p.spy")
        self.assertIsNone(err)
        self.assertTrue(cmp.changed)


# a syntax module whose ast_editor mutates the context (including __inject__) and the tree in place
MUTATING_AST = '''
def text_editor(text, original_text, context):
    context.setdefault(__name__, {})["items"] = ["a"]
    context["__all__"]["__inject__"].setdefault(__name__, {})["n"] = 1
    return text.replace("shout!", "word = 'hi'"), None

def ast_editor(tree, line_map, context):
    import ast
    mine = context[__name__]
    mine["items"].append("b")
    inj = context["__all__"]["__inject__"][__name__]
    inj["n"] += 1
    tree.body.append(ast.parse("seen = %r" % ((tuple(mine["items"]), inj["n"]),)).body[0])
    return tree
'''


class Step1CacheTests(TempModulesMixin):
    SRC = "syntax import mut_syn\nshout!\n"

    def calls(self):
        # the module is re-imported by every step, so count calls of call_text_editor instead
        return self.text_calls

    def setUp(self):
        super().setUp()
        self.module_path = self.write("mut_syn.py", MUTATING_AST)
        # the script lives next to the module, so the module is imported from the script's folder
        # and forgotten after each step (an edited module is then re-imported)
        self.script = self.write("m.spy", self.SRC)
        self.cache = model.Step1Cache()
        self.text_calls = 0
        original = model.call_text_editor

        def counting(*args, **kwargs):
            self.text_calls += 1
            return original(*args, **kwargs)
        model.call_text_editor = counting
        self.addCleanup(setattr, model, "call_text_editor", original)

    def test_step2_reuses_cached_step1(self):
        self.cache.get(self.SRC, self.script)
        self.assertEqual(self.cache.runs, 1)
        for _ in range(3):
            cmp, err = model.step_ast_from(*self.cache.get(self.SRC, self.script))
            self.assertIsNone(err)
            self.assertTrue(cmp.changed)
        self.assertEqual((self.cache.runs, self.cache.hits), (1, 3))
        self.assertEqual(self.calls(), 1)

    def test_text_change_invalidates(self):
        self.cache.get(self.SRC, "m.spy")
        res, err = self.cache.get(self.SRC + "x = 1\n", "m.spy")
        self.assertEqual(self.cache.runs, 2)
        self.assertIn("x = 1", res.new_text)
        self.cache.get(self.SRC + "x = 1\n", "m.spy")
        self.assertEqual(self.cache.runs, 2)

    def test_filename_change_invalidates(self):
        self.cache.get(self.SRC, "m.spy")
        self.cache.get(self.SRC, "other.spy")
        self.assertEqual(self.cache.runs, 2)

    def test_sys_path_change_invalidates(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        src = "syntax import hidden_syntax\nhello!\n"
        res, err = self.cache.get(src, "h.spy")
        self.assertEqual(err.stage, "syntax module")          # the error is cached too
        res, err = model.step_ast_from(*self.cache.get(src, "h.spy"))
        self.assertEqual((err.step, err.stage, self.cache.runs), ("to python", "syntax module", 1))
        res, err = self.cache.get(src, "h.spy", [hidden])
        self.assertIsNone(err)
        self.assertEqual(self.cache.runs, 2)
        self.cache.get(src, "h.spy", [hidden])
        self.assertEqual(self.cache.runs, 2)
        self.cache.get(src, "h.spy", [])
        self.assertEqual(self.cache.runs, 3)

    def test_repeated_step2_is_idempotent_despite_mutation(self):
        res, err = self.cache.get(self.SRC, self.script)
        dumps = []
        for _ in range(3):
            cmp, e = model.step_ast_from(*self.cache.get(self.SRC, self.script))
            self.assertIsNone(e)
            dumps.append(cmp.after_dump)
        self.assertEqual(dumps[0], dumps[1])
        self.assertEqual(dumps[1], dumps[2])
        self.assertIn("Constant(value='b')", dumps[0])
        self.assertIn("Constant(value=2)", dumps[0])
        self.assertNotIn("Constant(value=3)", dumps[0])
        # the cached step-1 context was not touched
        self.assertEqual(res.context["mut_syn"]["items"], ["a"])
        self.assertEqual(res.context["__all__"]["__inject__"]["mut_syn"]["n"], 1)
        self.assertEqual(self.cache.runs, 1)

    def test_step2_error_labels(self):
        # every step-1 failure keeps the step-1 label when surfaced through step 2
        cases = [
            ("x = 1\nsyntax import a\n", "directive"),
            ("syntax import no_such_mod_xyz\n", "syntax module"),
            ("syntax import syntax_import.examples.unless\nunless x\n    pass\n", "text_editor"),
            ("syntax import syntax_import.examples.pipe\nx = |> 1\n", "ast.parse"),
        ]
        for src, stage in cases:
            with self.subTest(stage=stage):
                cmp, err = model.step_ast_from(*model.Step1Cache().get(src, "e.spy"))
                self.assertIsNone(cmp)
                self.assertEqual((err.step, err.stage), ("to python", stage))
        self.write("bad_ast2.py", '''
def text_editor(text, original_text, context):
    return text, None
def ast_editor(tree, line_map, context):
    raise ValueError("ast_editor broke")
''')
        cmp, err = model.step_ast("syntax import bad_ast2\nx = 1\n", "a.spy")
        self.assertEqual((err.step, err.stage), ("AST", "ast_editor"))


class CloneTests(unittest.TestCase):
    def test_clone_copies_containers_and_shares_modules(self):
        import types as _types
        mod = _types.ModuleType("m")
        shared = [1, {"k": 2}]
        ctx = {"a": shared, "b": shared, "mod": mod, "t": (1, [2]), "s": {1, 2}, "__all__": {"__inject__": {"x": [1]}}}
        c = model._clone(ctx)
        self.assertEqual(c, ctx)
        self.assertIsNot(c["a"], shared)
        self.assertIs(c["a"], c["b"])                   # shared structure stays shared
        self.assertIs(c["mod"], mod)
        c["__all__"]["__inject__"]["x"].append(2)
        self.assertEqual(ctx["__all__"]["__inject__"]["x"], [1])


class GuiClearCacheTest(TempModulesMixin):
    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry("-3000-3000")
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def test_clear_cache_button_restarts_the_worker(self):
        from .test_idle_worker import process_alive
        app = self.app
        app.set_source(PIPE_SRC)
        app.step_to_python()
        app.step_ast()
        self.assertTrue(app.tp_text.get("1.0", "end-1c"))
        self.assertEqual(app.worker.last_cache, {"runs": 1, "hits": 1})
        old = app.worker.pid
        new = app.clear_cache()
        self.assertNotEqual(old, new)
        self.assertFalse(process_alive(old))
        self.assertEqual(app.tp_text.get("1.0", "end-1c"), "")
        self.assertEqual(app.ast_texts[0].get("1.0", "end-1c"), "")
        self.assertIsNone(app.current_error)
        self.assertIn("cache cleared", app.status_var.get())
        app.step_to_python()
        self.assertEqual(app.worker.last_cache, {"runs": 1, "hits": 0})
        self.assertTrue(app.tp_text.get("1.0", "end-1c"))
        pid = app.worker.pid
        app.destroy()
        self.assertFalse(process_alive(pid))

    def test_sys_path_change_restarts_the_worker(self):
        app = self.app
        app.set_source(PIPE_SRC)
        app.step_to_python()
        old = app.worker.pid
        app.add_sys_path_folder(self.tmp)
        self.assertNotEqual(app.worker.pid, old)
        self.assertEqual(app.worker.restart_reasons[-1], "sys.path folders changed")


class CliColorTests(TempModulesMixin):
    """Traceback colors of the CLI: forced on only for a color terminal, never when redirected."""

    def run_failing(self, extra_env=None, *args):
        path = self.write("boom.spy", "syntax import syntax_import.examples.pipe\ndata = [1]\ndata |> boom\n")
        env = dict(os.environ, PYTHONPATH=_bootstrap.SRC)
        for k in ("NO_COLOR", "PYTHON_COLORS", "FORCE_COLOR"):
            env.pop(k, None)
        env.update(extra_env or {})
        return subprocess.run([sys.executable, "-m", "syntax_import", *args, path], capture_output=True, env=env)

    def test_redirected_output_has_no_ansi(self):
        for extra in ({}, {"NO_COLOR": "1"}, {"PYTHON_COLORS": "0"}):
            with self.subTest(extra=extra):
                r = self.run_failing(extra)
                self.assertEqual(r.returncode, 1)
                self.assertIn(b"NameError", r.stderr)
                self.assertNotIn(b"\x1b", r.stderr)

    def test_explicit_color_request_is_honored_unless_no_color(self):
        if sys.version_info < (3, 13):
            self.skipTest("no colored tracebacks before 3.13")
        self.assertIn(b"\x1b", self.run_failing({"FORCE_COLOR": "1"}).stderr)
        self.assertNotIn(b"\x1b", self.run_failing({"FORCE_COLOR": "1"}, "--no-color").stderr)
        self.assertNotIn(b"\x1b", self.run_failing({"FORCE_COLOR": "1", "NO_COLOR": "1"}).stderr)

    def test_syntax_error_redirected_has_no_ansi(self):
        path = self.write("s.spy", "syntax import syntax_import.examples.unless\nunless x\n    pass\n")
        env = dict(os.environ, PYTHONPATH=_bootstrap.SRC)
        r = subprocess.run([sys.executable, "-m", "syntax_import", path], capture_output=True, env=env)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(b"\x1b", r.stderr)

    def test_color_decision(self):
        sys.path.insert(0, _bootstrap.SRC)
        from syntax_import import __main__ as cli
        self.assertFalse(cli.use_colors(no_color_flag=True))
        if sys.version_info < (3, 13):
            self.assertFalse(cli.use_colors())
        self.assertEqual(cli._colorize_kwargs(False), {"colorize": False} if sys.version_info >= (3, 13) else {})


class ReadonlyKeyTests(unittest.TestCase):
    def test_allowed_keys(self):
        try:
            from syntax_import.idle.app import readonly_key_allowed
        except Exception as exc:  # noqa: BLE001
            self.skipTest("tkinter/idlelib not available: %s" % exc)
        for ks in ("Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next", "Shift_L"):
            self.assertTrue(readonly_key_allowed(ks, 0), ks)
        self.assertTrue(readonly_key_allowed("c", 4))
        self.assertTrue(readonly_key_allowed("a", 4))
        for ks, st in (("a", 0), ("BackSpace", 0), ("Delete", 0), ("Return", 0), ("space", 0),
                       ("v", 4), ("x", 4), ("z", 4)):
            self.assertFalse(readonly_key_allowed(ks, st), (ks, st))


class GuiInteractionTest(TempModulesMixin):
    """Hidden-window checks: read-only-but-copyable panes, and the transformation error pane.

    The window is placed far off-screen (not withdrawn) so that it can receive keyboard focus."""

    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry("-3000-3000")
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def panes(self):
        a = self.app
        return [a.tp_text, a.tp_gutter, *a.ast_texts, a.out_text, a.error_text]

    def test_panes_are_copyable_but_not_editable(self):
        app, root = self.app, self.root
        app.set_source(PIPE_SRC)
        app.step_to_python()
        app.step_ast()
        app.notebook.select(0)
        for t in self.panes():
            with self.subTest(widget=str(t)):
                # bring the pane on screen so it can take keyboard focus
                if t is app.error_text:
                    app._set_error_view(True)
                else:
                    app._set_error_view(False)
                    for i in range(app.notebook.index("end")):
                        tab = app.notebook.nametowidget(app.notebook.tabs()[i])
                        if str(t).startswith(str(tab) + "."):
                            app.notebook.select(i)
                root.update()
                if not t.get("1.0", "end-1c"):
                    t.insert("1.0", "some text here")
                before = t.get("1.0", "end-1c")
                t.focus_force()
                root.update()
                for ks in ("z", "BackSpace", "Delete", "Return", "space"):
                    t.event_generate("<KeyPress>", keysym=ks)
                t.event_generate("<Control-KeyPress>", keysym="v")
                t.event_generate("<<Paste>>")
                t.event_generate("<<Cut>>")
                root.update()
                self.assertEqual(t.get("1.0", "end-1c"), before)
                # navigation works (line 1 may be empty, start at 1.0 and move down / right)
                t.mark_set("insert", "1.0")
                start = t.index("insert")
                t.event_generate("<KeyPress>", keysym="Down")
                t.event_generate("<KeyPress>", keysym="Right")
                root.update()
                self.assertNotEqual(t.index("insert"), start)
                # select all + copy
                t.event_generate("<Control-KeyPress>", keysym="a")
                root.update()
                self.assertTrue(t.tag_ranges("sel"))
                t.event_generate("<<Copy>>")
                root.update()
                # Tk puts the selected text on the clipboard, ending with a newline
                self.assertEqual(root.clipboard_get().replace("\r\n", "\n").rstrip("\n"), before.rstrip("\n"))

    def test_error_pane(self):
        app, root = self.app, self.root
        app.set_source("syntax import syntax_import.examples.unless\nunless x\n    pass\n")
        app.step_to_python()
        root.update()
        self.assertIsNotNone(app.current_error)
        self.assertTrue(app.error_view_shown)                 # normal panes hidden by default
        self.assertIn("SyntaxError", app.error_text.get("1.0", "end"))
        self.assertNotIn("\x1b", app.error_text.get("1.0", "end"))
        self.assertEqual(str(app.error_text.cget("foreground")), "#c00000")
        self.assertTrue(app.text.tag_ranges("SI_ERROR"))       # editor line highlight kept
        # the error pane has no colorizer: nothing tags its content
        self.assertFalse([tg for tg in app.error_text.tag_names() if app.error_text.tag_ranges(tg)
                          and tg not in ("sel",)])
        app.toggle_error_view()
        self.assertFalse(app.error_view_shown)
        app.toggle_error_view()
        self.assertTrue(app.error_view_shown)
        # a successful transform clears the error and returns to the normal view
        app.set_source(PIPE_SRC)
        app.step_to_python()
        self.assertIsNone(app.current_error)
        self.assertFalse(app.error_view_shown)
        self.assertEqual(app.error_text.get("1.0", "end-1c"), "")

    def test_error_alongside_when_auto_hide_is_off(self):
        app = self.app
        app.auto_hide_var.set(False)
        app.set_source("syntax import syntax_import.examples.unless\nunless x\n    pass\n")
        app.step_ast()
        self.assertIsNotNone(app.current_error)
        self.assertFalse(app.error_view_shown)
        self.assertIn("step to python (text_editor)", app.error_text.get("1.0", "end"))
        self.assertIn("step 1 (to python) failed", app.status_var.get())
        app.toggle_error_view()
        self.assertTrue(app.error_view_shown)

    def test_run_output_is_plain_text(self):
        import time
        app, root = self.app, self.root
        path = self.write("err.spy", "syntax import syntax_import.examples.pipe\ndata = [1]\ndata |> boom\n")
        app.open_path(path)
        app.step_run()
        t0 = time.time()
        while app.proc is not None and time.time() - t0 < 30:
            root.update()
            time.sleep(0.05)
        root.update()
        out = app.out_text.get("1.0", "end")
        self.assertIn("NameError", out)
        self.assertIn('line 3', out)
        self.assertNotIn("\x1b", out)


class GuiOutputCopyTest(TempModulesMixin):
    """The output of step 3 (Run): stdout, stderr, header and exit status are selectable and copyable."""

    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.tk = tk
            self.root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry("1200x800-3000-3000")
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def run_script(self):
        import time
        app, root = self.app, self.root
        path = self.write("run_copy.py", """
import sys
print("hello stdout")
print("oops stderr", file=sys.stderr)
print("second stdout line")
""")
        app.open_path(path)
        app.step_run()
        t0 = time.time()
        while app.proc is not None and time.time() - t0 < 30:
            root.update()
            time.sleep(0.02)
        root.update()
        out = app.out_text.get("1.0", "end-1c")
        for piece in ("hello stdout", "oops stderr", "second stdout line", "===== RUN", "[process exited with code 0]"):
            self.assertIn(piece, out)
        return out

    def clipboard(self):
        try:
            return self.root.clipboard_get().replace("\r\n", "\n")
        except self.tk.TclError:
            return None

    def set_clipboard(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

    def test_select_all_and_copy_gives_the_full_output(self):
        from syntax_import.idle.app import select_all
        out = self.run_script()
        t = self.app.out_text
        t.focus_force()
        self.root.update()
        select_all(t)
        self.root.update()
        self.set_clipboard("SENTINEL")
        t.event_generate("<<Copy>>")
        self.root.update()
        self.assertEqual(self.clipboard(), out)
        # Ctrl+C with a selection copies the selection
        t.tag_remove("sel", "1.0", "end")
        start = t.search("hello stdout", "1.0")
        t.tag_add("sel", start, "%s+12c" % start)
        self.set_clipboard("SENTINEL")
        t.event_generate("<Control-KeyPress>", keysym="c")
        self.root.update()
        self.assertEqual(self.clipboard(), "hello stdout")

    def test_copy_without_selection_and_copy_all_button(self):
        out = self.run_script()
        t = self.app.out_text
        t.focus_force()
        t.tag_remove("sel", "1.0", "end")
        self.root.update()
        self.set_clipboard("SENTINEL")
        t.event_generate("<Control-KeyPress>", keysym="c")
        self.root.update()
        self.assertEqual(self.clipboard(), out)
        self.set_clipboard("SENTINEL")
        self.assertEqual(self.app.copy_all_output(), out)
        self.root.update()
        self.assertEqual(self.clipboard(), out)
        labels = [t._readonly_menu.entrycget(i, "label") for i in range(t._readonly_menu.index("end") + 1)]
        self.assertIn("Copy all output", labels)

    def test_output_is_not_editable_and_selection_survives_streaming(self):
        out = self.run_script()
        t = self.app.out_text
        t.focus_force()
        self.root.update()
        before = t.get("1.0", "end")
        for ks in ("z", "BackSpace", "Delete", "Return", "space"):
            t.event_generate("<KeyPress>", keysym=ks)
        t.event_generate("<<Paste>>")
        t.event_generate("<<Cut>>")
        self.root.update()
        self.assertEqual(t.get("1.0", "end"), before)
        t.tag_add("sel", "2.0", "2.5")
        self.app._append_output("more output\n", "stdout")
        self.root.update()
        self.assertEqual([str(i) for i in t.tag_ranges("sel")], ["2.0", "2.5"])
        self.assertTrue(str(t.cget("inactiveselectbackground")))   # selection stays visible without focus

    def test_initial_window_shows_the_whole_toolbar(self):
        root, app = self.root, self.app
        root.update()
        self.assertGreaterEqual(root.winfo_width(), min(app.toolbar.winfo_reqwidth(), int(root.winfo_screenwidth() * 0.9)))
        if app.toolbar.winfo_reqwidth() > int(root.winfo_screenwidth() * 0.9):
            # the window is limited to 90% of the screen, so on a small screen (CI runners: 1024x768 or
            # 1280x1024) the toolbar cannot be shown completely
            self.skipTest("screen %dx%d is too small for the whole toolbar (needs %d px, window limit %d px)" % (
                root.winfo_screenwidth(), root.winfo_screenheight(), app.toolbar.winfo_reqwidth(),
                int(root.winfo_screenwidth() * 0.9)))
        buttons = [c for c in app.toolbar.winfo_children()]
        right = root.winfo_rootx() + root.winfo_width()
        for c in buttons:
            with self.subTest(widget=str(c)):
                self.assertTrue(c.winfo_ismapped())
                self.assertGreaterEqual(c.winfo_width(), c.winfo_reqwidth())
                self.assertLessEqual(c.winfo_rootx() + c.winfo_width(), right)


class GuiOutputDragSelectionTest(TempModulesMixin):
    """Dragging the mouse over stdout / stderr / traceback text in the Output pane selects it, and the
    selection is visible (the "sel" tag is above the stdout/stderr tags, which set a background)."""

    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.tk = tk
            self.root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry("+40+40")
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)
        self.root.lift()
        self.root.update()

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def wait_run(self, until_done):
        import time
        t0 = time.time()
        while time.time() - t0 < 30:
            self.root.update()
            if until_done():
                break
            time.sleep(0.02)
        self.root.update()

    def drag(self, widget, x1, y1, x2, y2):
        widget.event_generate("<ButtonPress-1>", x=x1, y=y1)
        steps = 8
        for k in range(1, steps + 1):
            widget.event_generate("<B1-Motion>", x=int(x1 + (x2 - x1) * k / steps), y=int(y1 + (y2 - y1) * k / steps))
            self.root.update()
        widget.event_generate("<ButtonRelease-1>", x=x2, y=y2)
        self.root.update()

    def drag_lines(self, first, last):
        t = self.app.out_text
        b1 = t.bbox("%d.0" % first)
        b2 = t.bbox("%d.end" % last)
        self.assertIsNotNone(b1)
        self.assertIsNotNone(b2)
        self.drag(t, b1[0] + 1, b1[1] + b1[3] // 2, b2[0] + max(b2[2] - 1, 1), b2[1] + b2[3] // 2)
        sel = t.tag_ranges("sel")
        return t.get(sel[0], sel[1]) if sel else ""

    def line_of(self, text):
        idx = self.app.out_text.search(text, "1.0")
        self.assertTrue(idx, text)
        return int(idx.split(".")[0])

    def test_sel_tag_is_above_the_stream_tags(self):
        t = self.app.out_text
        order = list(t.tag_names())          # lowest first
        for tag in ("stdout", "stderr", "info"):
            self.assertLess(order.index(tag), order.index("sel"), (tag, order))

    def test_drag_selects_stdout_stderr_and_traceback_after_exit(self):
        app = self.app
        path = self.write("drag.spy", """
import sys
print("stdout line one")
print("stderr line one", file=sys.stderr)
print("stdout line two")
raise ValueError("boom")
""")
        app.open_path(path)
        app.step_run()
        self.wait_run(lambda: app.proc is None)
        self.assertIn("ValueError: boom", app.out_text.get("1.0", "end"))
        lines = sorted(self.line_of(x) for x in ("stdout line one", "stderr line one", "stdout line two"))
        got = self.drag_lines(lines[0], lines[-1])
        for piece in ("stdout line one", "stderr line one", "stdout line two"):
            self.assertIn(piece, got)
        got = self.drag_lines(self.line_of("Traceback (most recent"), self.line_of("ValueError: boom"))
        self.assertIn("ValueError: boom", got)
        self.assertIn('File "', got)

    def test_drag_selects_while_the_process_is_running(self):
        app = self.app
        path = self.write("drag_slow.spy", """
import sys, time
print("stdout early")
print("stderr early", file=sys.stderr)
sys.stdout.flush()
sys.stderr.flush()
time.sleep(6)
print("late")
""")
        app.open_path(path)
        app.step_run()
        self.wait_run(lambda: "stderr early" in app.out_text.get("1.0", "end"))
        self.assertIsNotNone(app.proc)
        # stdout and stderr are separate pipes: either line may arrive first
        first, last = sorted((self.line_of("stdout early"), self.line_of("stderr early")))
        got = self.drag_lines(first, last)
        self.assertIn("stdout early", got)
        self.assertIn("stderr early", got)
        app.stop()
        self.wait_run(lambda: app.proc is None)


class GuiTeardownTest(TempModulesMixin):
    """Closing the window must not leave idlelib callbacks behind: a pending ColorDelegator.recolorize
    "after" script that fires after the widget is gone makes Tcl print
    'invalid command name "...recolorize" while executing ("after" script)'."""

    def make_app(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        root.geometry("-3000-3000")
        from syntax_import.idle.app import IdleApp
        return tk, root, IdleApp(root)

    def pump_other_root(self, tk, seconds=0.3):
        # Tcl timers are served per thread: events of another interpreter run the leftovers
        import time
        other = tk.Tk()
        other.withdraw()
        end = time.time() + seconds
        while time.time() < end:
            other.update()
            time.sleep(0.01)
        other.destroy()

    def test_destroy_cancels_pending_callbacks(self):
        tk, root, app = self.make_app()
        errors = []
        root.tk.createcommand("bgerror", lambda *msg: errors.append(msg))   # Tcl background errors
        app.set_source(PIPE_SRC)                      # schedules recolorization (editor and pane)
        app.step_to_python()
        self.assertTrue(root.tk.splitlist(root.tk.call("after", "info")))   # something is pending
        interp = root.tk
        app.destroy()
        self.assertEqual(interp.splitlist(interp.call("after", "info")), ())
        self.pump_other_root(tk)
        self.assertEqual(errors, [])

    def test_destroy_right_after_start_and_with_a_running_program(self):
        tk, root, app = self.make_app()
        errors = []
        root.tk.createcommand("bgerror", lambda *msg: errors.append(msg))
        path = self.write("tick.spy", "import time\nprint('x', flush=True)\ntime.sleep(5)\n")
        app.open_path(path)
        app.step_run()
        root.update()
        app.destroy()
        self.pump_other_root(tk)
        self.assertEqual(errors, [])
        self.assertIsNone(app._poll_after)


if __name__ == "__main__":
    unittest.main()
