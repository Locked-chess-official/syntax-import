import ast
import linecache
import os
import sys
import traceback
import unittest

import syntax_import
from syntax_import import SyntaxModuleError, compile_source, run_file, run_source, transform

from .helpers import TempModulesMixin

# a text editor that changes the line structure: every ``twice: stmt`` becomes two lines
DOUBLER = '''
import ast

RECORD = []

def text_editor(text, original_text, context):
    RECORD.append((text, original_text, dict(context)))
    out, line_map = [], {}
    for no, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        indent = line[: len(line) - len(stripped)]
        if stripped.startswith("twice:"):
            stmt = stripped[len("twice:"):].strip()
            for _ in range(2):
                out.append(indent + stmt)
                line_map[len(out)] = no
        else:
            out.append(line)
            line_map[len(out)] = no
    return "\\n".join(out) + "\\n", line_map

def ast_editor(tree, line_map, context):
    # synthesize a statement at the top: __doubled__ = True (positions filled in by fix_missing_locations)
    node = ast.parse("__doubled__ = True").body[0]
    for n in ast.walk(node):
        for attr in ("lineno", "end_lineno", "col_offset", "end_col_offset"):
            if hasattr(n, attr):
                delattr(n, attr)
    tree.body.insert(0, node)
    return tree
'''


def catch(exc_type, fn, *args, **kwargs):
    """assertRaises drops __traceback__, so catch manually to inspect the traceback."""
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    raise AssertionError("%s not raised" % exc_type.__name__)


def last_frame(exc):
    return traceback.extract_tb(exc.__traceback__)[-1]


class PipelineTests(TempModulesMixin):
    def test_plain_file_runs_as_python(self):
        path = self.write("plain.spy", "x = 40 + 2\nname = __name__\n")
        ns = run_file(path)
        self.assertEqual(ns["x"], 42)
        self.assertEqual(ns["name"], "__main__")
        self.assertEqual(ns["__file__"], path)

    def test_top_level_editor_receives_same_text_and_fresh_context(self):
        self.write("doubler.py", DOUBLER)
        src = "# c\nsyntax import doubler\nout = []\ntwice: out.append(1)\n"
        ns = run_source(src, "<t>")
        self.assertEqual(ns["out"], [1, 1])
        self.assertTrue(ns["__doubled__"])
        import doubler # type: ignore
        text, original, ctx = doubler.RECORD[-1]
        self.assertEqual(text, original)
        self.assertEqual(ctx, {"__all__": {"__inject__": {}}})
        self.assertNotIn("syntax import", text)            # directive removed before the call
        self.assertEqual(text.splitlines()[1], "")          # directive line replaced by an empty line
        self.assertEqual(len(text.splitlines()), len(src.splitlines()))

    def test_syntax_module_importable_as_normal_module(self):
        self.write("doubler.py", DOUBLER)
        import doubler # type: ignore
        self.assertTrue(callable(doubler.text_editor))

    def test_missing_exports(self):
        self.write("half.py", "def text_editor(t, o, c):\n    return t, None\n")
        with self.assertRaises(SyntaxModuleError) as cm:
            run_source("syntax import half\n", "<t>")
        self.assertIn("ast_editor", str(cm.exception))
        self.write("nothing.py", "X = 1\n")
        with self.assertRaises(SyntaxModuleError) as cm:
            run_source("syntax import nothing\n", "<t>")
        self.assertIn("text_editor", str(cm.exception))

    def test_unknown_module(self):
        with self.assertRaises(SyntaxModuleError) as cm:
            run_source("syntax import no_such_mod_xyz\n", "f.spy")
        self.assertIn("no_such_mod_xyz", str(cm.exception))
        self.assertIsInstance(cm.exception, ImportError)

    def test_bad_return_values(self):
        self.write("bad1.py", "def text_editor(t, o, c):\n    return t\ndef ast_editor(t, m, c):\n    return t\n")
        with self.assertRaises(TypeError):
            run_source("syntax import bad1\n", "<t>")
        self.write("bad2.py", "def text_editor(t, o, c):\n    return t, None\ndef ast_editor(t, m, c):\n    return 1\n")
        with self.assertRaises(TypeError):
            run_source("syntax import bad2\n", "<t>")

    def test_two_argument_ast_editor_and_in_place_edit(self):
        self.write("two.py", '''
def text_editor(text, original_text, context):
    return text, None
def ast_editor(tree, line_map):
    tree.body = tree.body[:1]   # in-place edit, returns None
''')
        ns = run_source("syntax import two\na = 1\nb = 2\n", "<t>")
        self.assertEqual(ns["a"], 1)
        self.assertNotIn("b", ns)

    def test_ast_editor_without_inspectable_signature(self):
        # like many C extension functions: inspect.signature() fails, only (tree, line_map) accepted
        self.write("opaque.py", '''
class _Opaque:
    __signature__ = "not a signature"     # makes inspect.signature() raise TypeError
    def __call__(self, tree, line_map):
        tree.body = tree.body[:1]
        return tree
def text_editor(text, original_text, context):
    return text, None
ast_editor = _Opaque()
''')
        ns = run_source("syntax import opaque\na = 1\nb = 2\n", "<t>")
        self.assertEqual(ns["a"], 1)
        self.assertNotIn("b", ns)

    def test_runtime_traceback_points_to_original_line(self):
        self.write("doubler.py", DOUBLER)
        path = self.write("script.spy", '''
            """doc"""
            syntax import doubler
            twice: x = 1
            twice: y = 2
            def f():
                return 1 / 0
            f()
            ''')
        exc = catch(ZeroDivisionError, run_file, path)
        frames = traceback.extract_tb(exc.__traceback__)
        mine = [fr for fr in frames if fr.filename == path]
        self.assertEqual([fr.lineno for fr in mine], [7, 6])
        self.assertEqual(mine[-1].line, "return 1 / 0")
        self.assertEqual(mine[0].line, "f()")

    def test_runtime_traceback_modified_mode(self):
        self.write("doubler.py", DOUBLER)
        path = self.write("script.spy", "syntax import doubler\ntwice: x = 1\n1 / 0\n")
        fr = last_frame(catch(ZeroDivisionError, run_file, path, show="modified"))
        self.assertEqual(fr.filename, syntax_import.modified_filename(path, "doubler"))
        self.assertEqual(fr.lineno, 4)       # modified code: blank, x=1, x=1, 1/0
        self.assertEqual(fr.line, "1 / 0")

    def test_syntax_error_in_modified_code_maps_to_original(self):
        self.write("doubler.py", DOUBLER)
        path = self.write("bad.spy", "syntax import doubler\ntwice: x = 1\ntwice: y = (\nz = 3\n")
        with self.assertRaises(SyntaxError) as cm:
            transform(self.read(path), path)
        err = cm.exception
        self.assertEqual(err.filename, path)
        self.assertEqual(err.lineno, 3)
        self.assertEqual(err.text, "twice: y = (")

    def test_syntax_error_raised_by_text_editor(self):
        src = "x = 1\nunless x\n    pass\n"
        with self.assertRaises(SyntaxError) as cm:
            transform("syntax import syntax_import.examples.unless\n" + src, "u.spy")
        self.assertEqual((cm.exception.filename, cm.exception.lineno), ("u.spy", 3))
        self.assertIn("colon", cm.exception.msg)

    def test_syntax_error_raised_by_ast_editor_is_mapped(self):
        src = "x = [1]\ny = (x\n    |> len)\nz = |> len\n"
        with self.assertRaises(SyntaxError) as cm:
            transform("syntax import syntax_import.examples.pipe\n" + src, "p.spy")
        self.assertEqual(cm.exception.lineno, 5)

    def test_compile_error_after_ast_edit_has_original_line(self):
        self.write("doubler.py", DOUBLER)
        with self.assertRaises(SyntaxError) as cm:
            compile_source("syntax import doubler\ntwice: x = 1\nreturn 5\n", "c.spy")
        self.assertEqual(cm.exception.lineno, 3)

    def test_future_import_after_directive(self):
        ns = run_source(
            '"""d"""\nsyntax import syntax_import.examples.unless\n'
            "from __future__ import annotations\n"
            "def f(x: Undefined) -> int:\n    return 1\nann = f.__annotations__\n",
            "<t>",
        )
        self.assertEqual(ns["ann"]["x"], "Undefined")

    def test_futures_of_runner_do_not_leak(self):
        ns = run_source("def f(x: int): pass\nann = f.__annotations__\n", "<t>")
        self.assertIs(ns["ann"]["x"], int)

    def test_name_and_argv(self):
        path = self.write("argv.spy", "import sys\nargs = list(sys.argv)\nname = __name__\n")
        ns = run_file(path, argv=[path, "a", "b"])
        self.assertEqual(ns["args"], [path, "a", "b"])
        self.assertEqual(ns["name"], "__main__")
        ns = run_file(path, module_name="lib")
        self.assertEqual(ns["name"], "lib")

    def test_string_source_registered_in_linecache(self):
        fr = last_frame(catch(KeyError, run_source, "d = {}\nd['missing']\n", "<my-snippet>"))
        self.assertEqual((fr.filename, fr.lineno, fr.line), ("<my-snippet>", 2, "d['missing']"))

    def test_bytes_source_with_encoding(self):
        src = "# -*- coding: latin-1 -*-\ns = 'caf\xe9'\n".encode("latin-1")
        ns = run_source(src, "<t>")
        self.assertEqual(ns["s"], "café")

    def test_get_current_source(self):
        self.write("peek.py", '''
import syntax_import
SEEN = []
def text_editor(text, original_text, context):
    SEEN.append(syntax_import.get_current_source())
    return text, None
def ast_editor(tree, line_map, context):
    return tree
''')
        run_source("syntax import peek\n", "peek.spy")
        import peek # type: ignore
        self.assertEqual((peek.SEEN[0].filename, peek.SEEN[0].module_name), ("peek.spy", "peek"))
        self.assertIsNone(syntax_import.get_current_source())


class ExampleTests(TempModulesMixin):
    def test_unless(self):
        ns = run_source(
            "syntax import syntax_import.examples.unless\n"
            "r = []\nfor i in range(4):\n    unless i % 2:\n        r.append(i)\n"
            "unless = 'ident'\n",
            "<t>",
        )
        self.assertEqual(ns["r"], [0, 2])
        self.assertEqual(ns["unless"], "ident")

    def test_pipe_and_line_map(self):
        src = (
            "syntax import syntax_import.examples.pipe\n"
            "xs = [3, 1, 2]\n"
            "r = xs  # comment\n"
            "    |> sorted   # c2\n"
            "    |> map(str, _)\n"
            "    |> ','.join\n"
            "s = '|> not a pipe'\n"
            "1 / 0\n"
        )
        res = transform(src, "p.spy")
        self.assertEqual(res.line_map.get(3), 3)
        self.assertEqual(res.line_map.get(4), 7)   # three continuation lines were joined
        self.assertEqual(last_frame(catch(ZeroDivisionError, exec, res.code, {})).lineno, 8)
        ns = {}
        try:
            exec(res.code, ns)
        except ZeroDivisionError:
            pass
        self.assertEqual(ns["r"], "1,2,3")
        self.assertEqual(ns["s"], "|> not a pipe")


if __name__ == "__main__":
    unittest.main()
