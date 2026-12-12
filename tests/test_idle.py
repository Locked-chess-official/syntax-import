"""Tests of syntax_import.idle: the tkinter-free model, plus a GUI smoke test when Tk is usable."""

import ast
import os
import subprocess
import sys
import types
import unittest

from syntax_import.examples import combo, pipe, unless
from syntax_import.idle import model

from .helpers import TempModulesMixin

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
        cmp = model.run_ast_stage(PIPE_SRC, "p.spy")
        self.assertTrue(cmp.changed)
        self.assertEqual(ast.dump(cmp.before), ast.dump(ast.parse(cmp.to_python.new_text)))
        self.assertIn("__pipe__", cmp.before_dump)
        self.assertNotIn("__pipe__", cmp.after_dump)
        self.assertTrue(cmp.marks_before and cmp.marks_after)
        self.assertNotIn("lineno", cmp.before_dump)
        with_attrs = model.run_ast_stage(PIPE_SRC, "p.spy", include_attributes=True)
        self.assertIn("lineno", with_attrs.after_dump)

    def test_unless_leaves_the_tree_unchanged(self):
        cmp = model.run_ast_stage("syntax import syntax_import.examples.unless\nunless 0:\n    a = 1\n", "u.spy")
        self.assertFalse(cmp.changed)
        self.assertEqual(cmp.before_dump, cmp.after_dump)

    def test_hidden_module_with_extra_path(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        cmp = model.run_ast_stage("syntax import hidden_syntax\nhello!\n", "h.spy", [hidden])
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
        self.assertEqual(cmd[3:], [os.path.abspath("dir/f.spy"), "x"])
        self.assertEqual(env["PYTHONPATH"].split(os.pathsep),
                         [os.path.normpath(self.tmp), model.package_root(), "old"])
        self.assertEqual(cwd, os.path.abspath("dir"))
        cmd, _, _ = model.build_run_command("f.spy", color=False, base_env={})
        self.assertIn("--no-color", cmd)

    def test_run_with_argv_and_hidden_module(self):
        hidden = os.path.join(self.tmp, "hidden")
        self.write("hidden/hidden_syntax.py", HIDDEN)
        path = self.write("prog/main.spy", "syntax import hidden_syntax\nimport sys\nhello!\n"
                                           "print(greeting, added, sys.argv[1:])\n")
        cmd, env, cwd = model.build_run_command(path, model.split_args('a "b c"'), [hidden], color=False)
        r = subprocess.run(cmd, env=env, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "hello True ['a', 'b c']")


class OutputHelperTests(unittest.TestCase):
    def test_ansi_parser(self):
        p = model.AnsiParser()
        self.assertEqual(p.feed("plain \x1b[1;35mTrace"), [("plain ", ()), ("Trace", ("ansi_bold", "ansi_magenta"))])
        self.assertEqual(p.feed("back\x1b["), [("back", ("ansi_bold", "ansi_magenta"))])   # split escape
        self.assertEqual(p.feed("0m ok\x1b[91mE\x1b[39m!"),
                         [(" ok", ()), ("E", ("ansi_bright_red",)), ("!", ())])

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


if __name__ == "__main__":
    unittest.main()
