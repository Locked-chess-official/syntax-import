
"""Step 2 (ast_editor) fails although step 1 succeeded: the converted code stays visible and the
error lines are marked in the To Python pane and in the editor."""

import os
import unittest

from syntax_import.idle import client, model

from .helpers import TempModulesMixin, new_window, offscreen

ASTFAIL = '''
import ast
from syntax_import.examples import pipe

def text_editor(text, original_text, context):
    return pipe.text_editor(text, original_text, context)

def ast_editor(tree, line_map, context):
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "boom":
            raise ValueError("boom here")
        if isinstance(node, ast.Name) and node.id == "syn":
            exc = SyntaxError("bad syn", (None, node.lineno, node.col_offset + 1, None))
            exc.end_lineno = node.end_lineno   # the 6-item form of the details is Python 3.10+
            raise exc
        if isinstance(node, ast.Name) and node.id == "noloc":
            raise RuntimeError("no location anywhere")
    return tree

def colorize_pattern(patterns, tags):
    raise RuntimeError("no location anywhere")
'''

# source lines: 1 directive, 2 a, 3 b, 4-5 continuations (joined into to-python line 3), 6 c
JOINED = "syntax import astfail\na = 1\nb = data\n    |> sorted\n    |> %s\nc = 2\n"


def marked_lines(widget, tag):
    ranges = widget.tag_ranges(tag)
    out = set()
    for i in range(0, len(ranges), 2):
        l1, c1 = map(int, str(ranges[i]).split("."))
        l2, c2 = map(int, str(ranges[i + 1]).split("."))
        out.update(range(l1, l2 if c2 == 0 else l2 + 1))
    return sorted(out)


class Step2LocationTests(TempModulesMixin):
    def setUp(self):
        super().setUp()
        self.write("astfail.py", ASTFAIL)
        self.fn = os.path.join(self.tmp, "s.spy")

    def test_exception_with_node_local(self):
        cmp, err = model.step_ast(JOINED % "boom", self.fn)
        self.assertIsNone(cmp)
        self.assertEqual((err.step, err.stage), ("AST", "ast_editor"))
        self.assertEqual(err.tp_lines, (3,))
        self.assertEqual(err.source_lines, (3, 4, 5))

    def test_syntax_error_keeps_to_python_location(self):
        cmp, err = model.step_ast(JOINED % "syn", self.fn)
        self.assertEqual(err.lineno, 3)            # reported line is in the source, as before
        self.assertEqual(err.tp_lines, (3,))
        self.assertEqual(err.source_lines, (3, 4, 5))

    def test_single_source_line(self):
        src = "syntax import astfail\na = 1\nb = data |> boom\nc = 2\n"
        cmp, err = model.step_ast(src, self.fn)
        self.assertEqual(err.tp_lines, (3,))
        self.assertEqual(err.source_lines, (3,))

    def test_multiline_range(self):
        tp = model.run_text_stage(JOINED % "len", self.fn)
        self.assertEqual(model.source_lines_for(tp, 2, 3), (2, 3, 4, 5))
        self.assertEqual(model.source_lines_for(tp, 3, 4), (3, 4, 5, 6))
        self.assertEqual(model.source_lines_for(tp, 1, 4), (1, 2, 3, 4, 5, 6))

    def test_no_location(self):
        src = "syntax import astfail\na = 1\nb = noloc\n"
        # raised inside the loop while node is the 'noloc' name: located
        cmp, err = model.step_ast(src, self.fn)
        self.assertEqual(err.tp_lines, (3,))
        # raised at the top level of ast_editor, no node available
        self.write("astfail2.py", ASTFAIL.replace(
            '        if isinstance(node, ast.Name) and node.id == "noloc":\n            raise RuntimeError("no location anywhere")\n',
            "").replace("    return tree\n\ndef colorize", "    raise KeyError('top level')\n\ndef colorize"))
        cmp, err = model.step_ast(src.replace("astfail", "astfail2"), self.fn)
        self.assertEqual((err.step, err.stage), ("AST", "ast_editor"))
        self.assertIn("top level", err.text)
        self.assertEqual(err.tp_lines, ())
        self.assertEqual(err.source_lines, ())

    def test_step1_errors_have_no_step2_location(self):
        res, err = model.step_to_python("syntax import astfail\nx = (\n", self.fn)
        self.assertIsNotNone(err)
        self.assertEqual(err.tp_lines, ())


class WorkerStep2LocationTests(TempModulesMixin):
    def setUp(self):
        super().setUp()
        self.write("astfail.py", ASTFAIL)
        self.s = client.WorkerSession()

    def tearDown(self):
        self.s.close()
        super().tearDown()

    def test_worker_reports_location_and_converted_code(self):
        cmp, err = self.s.step_ast(JOINED % "boom", os.path.join(self.tmp, "s.spy"), [self.tmp])
        self.assertIsNone(cmp)
        self.assertEqual((err.step, err.stage), ("AST", "ast_editor"))
        self.assertEqual(tuple(err.tp_lines), (3,))
        self.assertEqual(tuple(err.source_lines), (3, 4, 5))
        self.assertIsNotNone(err.to_python)
        self.assertIn("__pipe__ | boom", err.to_python.new_text)
        self.assertEqual([tuple(r) for r in err.to_python.mapping_rows()], [(1, 1), (2, 2), (3, 3), (4, 6)])

    def test_worker_step1_error_through_step2(self):
        cmp, err = self.s.step_ast("syntax import nosuchmodule_xyz\nx = 1\n", os.path.join(self.tmp, "s.spy"), [self.tmp])
        self.assertEqual(err.step, "to python")
        self.assertEqual(tuple(err.tp_lines), ())


class GuiStep2FailureTest(TempModulesMixin):
    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        # Mapped but far off-screen (not withdrawn): the panes get a real size, like in GuiInteractionTest.
        self.root.geometry(offscreen())
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)
        self.write("astfail.py", ASTFAIL)
        self.app.add_sys_path_folder(self.tmp)

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def check_marked(self, tp_lines, src_lines):
        from syntax_import.idle.app import ERROR_TAG, TP_AST_ERROR_TAG
        app = self.app
        self.assertEqual(marked_lines(app.tp_text, TP_AST_ERROR_TAG), list(tp_lines))
        self.assertEqual(marked_lines(app.text, ERROR_TAG), list(src_lines))

    def test_step2_directly_then_to_python(self):
        from syntax_import.idle.app import ERROR_TAG, TP_AST_ERROR_TAG
        app = self.app
        src = JOINED % "boom"
        app.set_source(src)
        self.assertIsNone(app.step_ast())
        self.assertTrue(app.error_view_shown)
        self.assertIn("__pipe__ | boom", app.tp_text.get("1.0", "end-1c"))
        self.check_marked([3], [3, 4, 5])
        # back to the normal view: the converted code is there
        app.show_normal_view()
        self.assertIn("__pipe__ | boom", app.tp_text.get("1.0", "end-1c"))
        # clicking To Python keeps the code, the marks and the step-2 error
        app.show_error_view()
        app.step_to_python()
        self.assertFalse(app.error_view_shown)
        self.assertIn("__pipe__ | boom", app.tp_text.get("1.0", "end-1c"))
        self.assertIsNotNone(app.current_error)
        self.check_marked([3], [3, 4, 5])
        # edit: marks are cleared
        app.text.insert("end", "d = 4\n")
        app.text.edit_modified(True)
        self.root.update()
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())
        self.assertEqual(app.text.tag_ranges(ERROR_TAG), ())

    def test_step1_first_then_step2_then_clear_cache(self):
        from syntax_import.idle.app import ERROR_TAG, TP_AST_ERROR_TAG
        app = self.app
        app.set_source(JOINED % "syn")
        app.step_to_python()
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())
        self.assertIsNone(app.step_ast())
        self.check_marked([3], [3, 4, 5])
        app.step_to_python()
        self.check_marked([3], [3, 4, 5])
        app.clear_cache()
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())
        self.assertEqual(app.text.tag_ranges(ERROR_TAG), ())
        self.assertIsNone(app._ast_failure)

    def test_success_clears_marks_and_step1_error_unchanged(self):
        from syntax_import.idle.app import ERROR_TAG, TP_AST_ERROR_TAG
        app = self.app
        app.set_source(JOINED % "boom")
        app.step_ast()
        self.check_marked([3], [3, 4, 5])
        app.set_source(JOINED % "len")
        self.assertIsNotNone(app.step_ast())
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())
        self.assertEqual(app.text.tag_ranges(ERROR_TAG), ())
        # step-1 error: unchanged behaviour, only its own line highlighted
        app.set_source("syntax import syntax_import.examples.unless\nunless x\n")
        self.assertIsNone(app.step_to_python())
        self.assertEqual(app.current_error.step, "to python")
        self.assertEqual(marked_lines(app.text, ERROR_TAG), [2])
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())

    def test_unknown_location_shows_code_without_marks(self):
        from syntax_import.idle.app import TP_AST_ERROR_TAG
        app = self.app
        self.write("astfail2.py", ASTFAIL.replace(
            '        if isinstance(node, ast.Name) and node.id == "noloc":\n            raise RuntimeError("no location anywhere")\n',
            "").replace("    return tree\n\ndef colorize", "    raise KeyError('top level')\n\ndef colorize"))
        app.set_source("syntax import astfail2\na = 1\nb = 2\n")
        self.assertIsNone(app.step_ast())
        self.assertIn("b = 2", app.tp_text.get("1.0", "end-1c"))
        self.assertEqual(app.tp_text.tag_ranges(TP_AST_ERROR_TAG), ())
