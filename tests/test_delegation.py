import traceback
import unittest

from syntax_import import DelegationStep, run_file, run_source, transform

from .helpers import TempModulesMixin

# inserts one synthesized line at the very top (None in line_map) and records its arguments
HEADER = '''
CALLS = []

def text_editor(text, original_text, context):
    CALLS.append(("text", text, original_text, dict(context)))
    context.setdefault(__name__, {})["note"] = "from-text-stage"
    lines = text.splitlines()
    out = ["header_seen = True"] + lines
    line_map = [None] + list(range(1, len(lines) + 1))
    return "\\n".join(out) + "\\n", line_map

def ast_editor(tree, line_map, context):
    CALLS.append(("ast", context[__name__].get("note"), line_map))
    return tree
'''

# expands every ``twice: stmt`` into two lines; ``bad!`` raises SyntaxError (line numbers of the received text)
TWICE = '''
CALLS = []

def text_editor(text, original_text, context):
    CALLS.append(("text", text, original_text, dict(context)))
    out, line_map = [], {}
    for no, line in enumerate(text.splitlines(), 1):
        if line.strip() == "bad!":
            raise SyntaxError("twice does not understand bad!", (None, no, 1, line))
        if line.startswith("twice:"):
            for _ in range(2):
                out.append(line[len("twice:"):].strip())
                line_map[len(out)] = no
        else:
            out.append(line)
            line_map[len(out)] = no
    return "\\n".join(out) + "\\n", line_map

def ast_editor(tree, line_map, context):
    CALLS.append(("ast", context["__all__"].get("index"), line_map))
    return tree
'''

COMBO = '''
from syntax_import import delegate_text, delegate_ast
import header, twice

MODULES = [header, twice]
TRACE = []

def after(step):
    TRACE.append((step.name, step.index))

def text_editor(text, original_text, context):
    return delegate_text(MODULES, text, original_text, context, after=after)

def ast_editor(tree, line_map, context):
    return delegate_ast(MODULES, tree, line_map, context)
'''


class DelegationTests(TempModulesMixin):
    def setUp(self):
        super().setUp()
        self.write("header.py", HEADER)
        self.write("twice.py", TWICE)
        self.write("combo.py", COMBO)

    def test_chain_runs_in_order_and_passes_context(self):
        src = "# top\nsyntax import combo\nout = []\ntwice: out.append(1)\n"
        ns = run_source(src, "c.spy")
        self.assertEqual(ns["out"], [1, 1])
        self.assertTrue(ns["header_seen"])

        import combo, header, twice # type: ignore
        self.assertEqual(combo.TRACE, [("header", 0), ("twice", 1)])
        _, h_text, h_orig, h_ctx = header.CALLS[0]
        _, t_text, t_orig, t_ctx = twice.CALLS[0]
        # original text is the same for every sub-module; the second one receives the output of the first
        self.assertEqual(h_text, h_orig)
        self.assertEqual(t_orig, h_orig)
        self.assertNotEqual(t_text, t_orig)
        self.assertTrue(t_text.startswith("header_seen = True\n"))
        # when delegated, the context carries delegation info under context["__all__"]
        h_all, t_all = h_ctx["__all__"], t_ctx["__all__"]
        self.assertEqual(h_all["delegator"], "combo")
        self.assertEqual(h_all["delegation_chain"], ("combo",))
        self.assertEqual(t_all["modules"], ("header", "twice"))
        self.assertEqual(t_all["index"], 1)
        self.assertEqual(len(t_all["previous_steps"]), 1)
        self.assertIsInstance(t_all["previous_steps"][0], DelegationStep)
        # line_map given to twice: its input line -> original line (line 1 is synthesized)
        self.assertIsNone(t_all["line_map"].get(1))
        self.assertEqual(t_all["line_map"].get(4), 3)
        # data of header lives under its own module name, not at the top level of the context
        self.assertNotIn("note", h_ctx)
        # the AST stage gets the same context back
        self.assertEqual(header.CALLS[1][:2], ("ast", "from-text-stage"))
        self.assertEqual(twice.CALLS[1][1], 1)

    def test_composed_line_map(self):
        res = transform("syntax import combo\nx = 1\ntwice: y = 2\nz = 3\n", "c.spy")
        # new code: header_seen, '', x=1, y=2, y=2, z=3
        self.assertEqual(res.line_map.get(1), None)
        self.assertEqual([res.line_map.get(i) for i in range(2, 7)], [1, 2, 3, 3, 4])

    def test_runtime_traceback_through_delegation(self):
        path = self.write("d.spy", "syntax import combo\ntwice: a = 1\ntwice: b = 2\n\nc = 1 / 0\n")
        try:
            run_file(path)
        except ZeroDivisionError as exc:
            fr = traceback.extract_tb(exc.__traceback__)[-1]
        else:
            self.fail("Expected ZeroDivisionError")
        self.assertEqual((fr.filename, fr.lineno, fr.line), (path, 5, "c = 1 / 0"))

    def test_syntax_error_from_delegated_module_is_mapped(self):
        with self.assertRaises(SyntaxError) as cm:
            transform("syntax import combo\nx = 1\n\nbad!\n", "e.spy")
        err = cm.exception
        self.assertEqual((err.filename, err.lineno, err.text), ("e.spy", 4, "bad!"))
        self.assertIn("twice", err.msg)

    def test_nested_delegation(self):
        self.write("outer.py", '''
from syntax_import import make_composite
text_editor, ast_editor = make_composite("combo")
''')
        ns = run_source("syntax import outer\nl = []\ntwice: l.append(0)\n", "o.spy")
        self.assertEqual(ns["l"], [0, 0])
        import twice # type: ignore
        ctx = twice.CALLS[0][3]
        self.assertEqual(ctx["__all__"]["delegation_chain"], ("outer", "combo"))
        self.assertEqual(ctx["__all__"]["line_map"].get(4), 3)

    def test_conflict_resolution_by_order_and_hooks(self):
        # A real conflict: module shout rewrites twice: into TWICE:, which twice no longer
        # recognizes -- the composite module fixes this with a before hook.
        self.write("shout.py", '''
def text_editor(text, original_text, context):
    return text.replace("twice:", "TWICE:"), None
def ast_editor(tree, line_map, context):
    return tree
''')
        self.write("fixed.py", '''
from syntax_import import delegate_text, delegate_ast
import shout, twice
MODULES = [shout, twice]

def before(index, module, text, ctx):
    if module is twice:
        return text.replace("TWICE:", "twice:")   # same line structure, so returning a str is enough

def text_editor(text, original_text, context):
    return delegate_text(MODULES, text, original_text, context, before=before)

def ast_editor(tree, line_map, context):
    return delegate_ast(MODULES, tree, line_map, context)
''')
        ns = run_source("syntax import fixed\nl = []\ntwice: l.append(1)\n", "f.spy")
        self.assertEqual(ns["l"], [1, 1])

    def test_after_hook_can_rewrite_with_line_map(self):
        self.write("hooked.py", '''
from syntax_import import delegate_text, delegate_ast
import twice

def after(step):
    # append one line and give the map new text -> text received by the hook
    n = len(step.output_text.splitlines())
    return step.output_text + "tail = 1\\n", list(range(1, n + 1)) + [None]

def text_editor(text, original_text, context):
    return delegate_text([twice], text, original_text, context, after=after)

def ast_editor(tree, line_map, context):
    return delegate_ast([twice], tree, line_map, context)
''')
        res = transform("syntax import hooked\ntwice: a = 1\n", "h.spy")
        self.assertIn("tail = 1", res.new_text)
        self.assertEqual(res.line_map.get(4), None)
        self.assertEqual(res.line_map.resolve(4), 2)


class ExampleComboTests(TempModulesMixin):
    def test_combo_example(self):
        src = (
            '"""doc"""\n'
            "syntax import syntax_import.examples.combo\n"
            "items = []\n"
            "unless items\n"
            "        |> len:\n"
            "    msg = 'empty'\n"
            "n = [1, 2] |> sum\n"
        )
        ns = run_source(src, "<combo>")
        self.assertEqual((ns["msg"], ns["n"]), ("empty", 3))

    def test_wrong_order_shows_the_conflict(self):
        self.write("badcombo.py", '''
from syntax_import import make_composite
from syntax_import.examples import pipe, unless
text_editor, ast_editor = make_composite(unless, pipe)   # wrong order
''')
        with self.assertRaises(SyntaxError) as cm:
            transform("syntax import badcombo\nunless x\n    |> len:\n    pass\n", "b.spy")
        self.assertEqual(cm.exception.lineno, 2)
        self.assertIn("colon", cm.exception.msg)


if __name__ == "__main__":
    unittest.main()
