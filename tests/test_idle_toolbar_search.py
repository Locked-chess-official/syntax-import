"""Tests of the 0.4.0 editor features: the toolbar layout, sys.argv[1:] handling and search / replace."""

import os
import time
import types
import unittest

from syntax_import.idle import model, search

from .helpers import TempModulesMixin, new_window, offscreen, pump_events

PIPE_SRC = "syntax import syntax_import.examples.pipe\nx = [3, 1, 2]\ny = x\n    |> sorted\n    |> list\nz = y |> len\n"


class SearchCoreTests(unittest.TestCase):
    TEXT = "Foo foo\nbar foobar\n"

    def spans(self, query, **kw):
        return search.find_all(search.compile_query(query, search.SearchOptions(**kw)), self.TEXT)

    def test_text_mode_is_literal_and_case_insensitive_by_default(self):
        self.assertEqual(self.spans("foo"), [(0, 3), (4, 7), (12, 15)])
        self.assertEqual(self.spans("foo", match_case=True), [(4, 7), (12, 15)])
        self.assertEqual(self.spans("o+"), [])                   # "+" is not special in text mode
        self.assertEqual(self.spans("o\no"), [])

    def test_whole_word(self):
        self.assertEqual(self.spans("foo", whole_word=True), [(0, 3), (4, 7)])
        self.assertEqual(self.spans("foo.", mode="regex", whole_word=True), [])

    def test_wildcard(self):
        self.assertEqual(self.spans("f*r", mode="wildcard"), [(12, 18)])
        self.assertEqual(self.spans("b?r", mode="wildcard"), [(8, 11), (15, 18)])
        self.assertEqual(self.spans("o.", mode="wildcard"), [])   # "." is literal

    def test_regex_is_multiline(self):
        self.assertEqual(self.spans(r"^\w+", mode="regex"), [(0, 3), (8, 11)])
        self.assertEqual(self.spans(r"o+$", mode="regex"), [(5, 7)])

    def test_invalid_queries(self):
        for query, mode in (("", "text"), ("(", "regex"), ("[a", "regex"), ("x", "nosuchmode")):
            with self.subTest(query=query, mode=mode):
                with self.assertRaises(search.SearchError):
                    search.compile_query(query, search.SearchOptions(mode=mode))

    def test_find_next_forward_backward_and_wrap(self):
        p = search.compile_query("foo", search.SearchOptions())
        t = self.TEXT
        self.assertEqual(search.find_next(p, t, 0), (0, 3, False))
        self.assertEqual(search.find_next(p, t, 3), (4, 7, False))
        self.assertEqual(search.find_next(p, t, 15), (0, 3, True))
        self.assertIsNone(search.find_next(p, t, 15, wrap=False))
        self.assertEqual(search.find_next(p, t, 12, backwards=True), (4, 7, False))
        self.assertEqual(search.find_next(p, t, 0, backwards=True), (12, 15, True))
        self.assertIsNone(search.find_next(p, t, 0, backwards=True, wrap=False))

    def test_empty_matches_do_not_loop(self):
        p = search.compile_query("^", search.SearchOptions(mode="regex"))
        pos, seen = 0, []
        for _ in range(5):
            start, end, _ = search.find_next(p, self.TEXT, pos)
            seen.append(start)
            pos = end
        self.assertEqual(seen, [8, 19, 0, 8, 19])      # the empty match at the position itself is skipped

    def test_replace_all(self):
        p = search.compile_query(r"(o+)", search.SearchOptions(mode="regex"))
        self.assertEqual(search.replace_all(p, "foo boo", r"<\1>", "regex"), [(1, 3, "<oo>"), (5, 7, "<oo>")])
        self.assertEqual(search.replace_all(p, "foo", r"<\1>", "text"), [(1, 3, r"<\1>")])   # literal
        with self.assertRaises(search.SearchError):
            search.replace_all(p, "foo", r"\2", "regex")

    def test_line_index(self):
        li = search.LineIndex("ab\ncd\n\nef")
        self.assertEqual([li.to_index(o) for o in (0, 2, 3, 6, 7, 8)], ["1.0", "1.2", "2.0", "3.0", "4.0", "4.1"])
        self.assertEqual([li.to_offset(i) for i in ("1.0", "2.1", "4.1")], [0, 4, 8])


class ArgvEntriesTests(unittest.TestCase):
    def test_command_lines_are_appended_in_order(self):
        a = model.ArgvEntries()
        self.assertEqual(a.add_command_line('x "y z"', windows=False), ["x", "y z"])
        self.assertEqual(a.add_command_line("-v -v", windows=False), ["-v", "-v"])
        self.assertEqual(a.entries, ["x", "y z", "-v", "-v"])       # appended, duplicates kept

    def test_quoting_rules(self):
        a = model.ArgvEntries()
        a.add_command_line(r"a\ b 'c d' \"q\" ''", windows=False)
        self.assertEqual(a.entries, ["a b", "c d", '"q"', ""])
        w = model.ArgvEntries()
        w.add_command_line(r'C:\dir\f.txt "x y"', windows=True)
        self.assertEqual(w.entries, [r"C:\dir\f.txt", "x y"])

    def test_unparsable_text_adds_nothing(self):
        a = model.ArgvEntries(["keep"])
        with self.assertRaises(ValueError):
            a.add_command_line('"unterminated')
        self.assertEqual(a.entries, ["keep"])
        self.assertEqual(a.add_command_line("   "), [])
        self.assertEqual(a.entries, ["keep"])

    def test_move_remove_clear(self):
        a = model.ArgvEntries("abcd")
        self.assertEqual(a.move(2, -1), 1)
        self.assertEqual(a.entries, ["a", "c", "b", "d"])
        self.assertEqual(a.move(0, -5), 0)
        self.assertEqual(a.move(3, 5), 3)
        self.assertEqual(a.remove_at(1), "c")
        self.assertEqual(a.entries, ["a", "b", "d"])
        a.clear()
        self.assertEqual((a.entries, len(a)), ([], 0))
        with self.assertRaises(TypeError):
            a.extend([1])


class GuiAppCase(TempModulesMixin):
    """Base: an IdleApp in a mapped window far off-screen."""

    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.tk = tk
            self.root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry(offscreen("1200x800"))
        from syntax_import.idle import app as app_module
        self.app_module = app_module
        self.app = app_module.IdleApp(self.root)
        self.root.update()

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def buttons(self, widget):
        out = []
        for child in widget.winfo_children():
            if child.winfo_class() == "TButton":
                out.append(child)
            out += self.buttons(child)
        return out


class GuiToolbarLayoutTest(GuiAppCase):
    def test_step_buttons_are_a_3_by_2_grid_on_the_left(self):
        app = self.app
        want = {"1. To Python": (0, 0), "2. AST": (0, 1), "3. Run": (1, 0), "Stop": (1, 1),
                "Show error": (2, 0), "Clear cache": (2, 1)}
        self.assertEqual(set(app.step_buttons), set(want))
        for label, (row, col) in want.items():
            info = app.step_buttons[label].grid_info()
            self.assertEqual((int(info["row"]), int(info["column"])), (row, col), label)
            self.assertIs(app.step_buttons[label].master, app.steps_frame)
        self.assertIs(app.error_button, app.step_buttons["Show error"])

    def test_two_buttons_stacked_on_the_right(self):
        app = self.app
        self.assertEqual(app.add_path_button.cget("text"), "Add sys.path folder...")
        self.assertEqual(app.add_argv_button.cget("text"), "Add sys.argv...")
        rows = [(int(b.grid_info()["row"]), int(b.grid_info()["column"])) for b in (app.add_path_button, app.add_argv_button)]
        self.assertEqual(rows, [(0, 0), (1, 0)])
        self.root.update()
        steps, mid, side = app.steps_frame, app.argv_frame, app.side_frame
        self.assertLess(steps.winfo_rootx() + steps.winfo_width(), mid.winfo_rootx() + 1)
        self.assertLessEqual(mid.winfo_rootx() + mid.winfo_width(), side.winfo_rootx() + 1)
        self.assertLess(app.add_path_button.winfo_rooty(), app.add_argv_button.winfo_rooty())
        self.assertEqual(app.add_path_button.winfo_rootx(), app.add_argv_button.winfo_rootx())

    def test_toolbar_fits_a_1024x768_screen(self):
        """The window is limited to 90% of the screen; the whole toolbar needs far less than that of
        a 1024 px wide screen (it needed 1014 px with the old single row)."""
        app, root = self.app, self.root
        root.update()
        self.assertLessEqual(app.toolbar.winfo_reqwidth() + 16, int(1024 * 0.9))
        self.assertLessEqual(app.toolbar.winfo_reqheight(), 200)
        right = root.winfo_rootx() + root.winfo_width()
        for b in self.buttons(app.toolbar):
            with self.subTest(button=b.cget("text")):
                self.assertTrue(b.winfo_ismapped())
                self.assertGreaterEqual(b.winfo_width(), b.winfo_reqwidth())
                self.assertLessEqual(b.winfo_rootx() + b.winfo_width(), right)
        self.assertLessEqual(root.minsize()[0], int(root.winfo_screenwidth() * 0.9))
        self.assertGreaterEqual(root.minsize()[0], app.toolbar.winfo_reqwidth())

    def test_function_keys_still_bound(self):
        for key in ("<F5>", "<F6>", "<F7>", "<F8>", "<F9>", "<F3>", "<Shift-F3>", "<Control-f>", "<Control-h>"):
            self.assertTrue(self.root.bind(key), key)

    def test_step_buttons_invoke_their_steps(self):
        app = self.app
        app.set_source(PIPE_SRC)
        app.step_buttons["1. To Python"].invoke()
        self.assertIn("__pipe__", app.tp_text.get("1.0", "end"))
        app.step_buttons["2. AST"].invoke()
        self.assertTrue(app.hunks)
        app.step_buttons["Clear cache"].invoke()
        self.assertEqual(app.tp_text.get("1.0", "end-1c"), "")


class GuiArgvTest(GuiAppCase):
    def fill_dialog(self, text, press="ok"):
        """Type into the "Add sys.argv" prompt once it is open, then press a button."""
        def act():
            dlg = self.app.active_dialog
            self.assertIsNotNone(dlg)
            dlg.var.set(text)
            self.root.update_idletasks()
            getattr(dlg, press)()
        self.root.after(50, act)

    def test_dialog_adds_split_words_and_repeated_adds_append(self):
        app = self.app
        self.fill_dialog('a "b c" d')
        self.assertEqual(app.add_sys_argv(), ["a", "b c", "d"])
        self.assertEqual(app.argv.entries, ["a", "b c", "d"])
        self.fill_dialog("-v --name='x y'")
        self.assertEqual(app.add_sys_argv(), ["-v", "--name=x y"])
        self.assertEqual(app.argv.entries, ["a", "b c", "d", "-v", "--name=x y"])   # appended, not replaced
        self.fill_dialog("a")
        app.add_sys_argv()
        self.assertEqual(app.argv.entries[-1], "a")
        self.assertEqual(len(app.argv), 6)
        self.assertEqual(list(app.argv_list.get(0, "end")), app.argv.entries)
        self.assertEqual(app.argv_summary_var.get(), repr(app.argv.entries))
        self.assertIsNone(app.active_dialog)

    def test_cancel_and_blank_add_nothing(self):
        app = self.app
        app.argv.extend(["keep"])
        self.fill_dialog("x y", press="cancel")
        self.assertIsNone(app.add_sys_argv())
        self.fill_dialog("   ")
        self.assertEqual(app.add_sys_argv(), [])
        self.assertEqual(app.argv.entries, ["keep"])

    def test_unparsable_text_cannot_be_confirmed(self):
        app = self.app

        def act():
            dlg = app.active_dialog
            dlg.var.set('"oops')
            self.root.update_idletasks()
            self.assertTrue(dlg.ok_button.instate(["disabled"]))
            self.assertIn("cannot parse", dlg.preview.cget("text"))
            dlg.ok()                       # ignored: still open
            self.assertTrue(dlg.top.winfo_exists())
            dlg.var.set('"fixed"')
            self.root.update_idletasks()
            self.assertIn("1 argument", dlg.preview.cget("text"))
            dlg.ok()
        self.root.after(50, act)
        self.assertEqual(app.add_sys_argv(), ["fixed"])

    def test_list_up_down_remove(self):
        app = self.app
        app.add_argv_text("a b c d")
        app.argv_list.selection_set(2)
        app.move_sys_argv(-1)
        self.assertEqual(app.argv.entries, ["a", "c", "b", "d"])
        self.assertEqual(app.argv_list.curselection(), (1,))
        app.move_sys_argv(1)
        app.move_sys_argv(1)
        self.assertEqual(app.argv.entries, ["a", "b", "d", "c"])
        app.argv_list.selection_clear(0, "end")
        app.argv_list.selection_set(0)
        app.argv_list.selection_set(2)
        app.remove_sys_argv()
        self.assertEqual(app.argv.entries, ["b", "c"])
        self.assertEqual(list(app.argv_list.get(0, "end")), ["b", "c"])

    def test_clear_all_button(self):
        app = self.app
        app.add_argv_text("a b")
        app.add_argv_text("c")
        buttons = {b.cget("text"): b for b in self.buttons(app.argv_tab)}
        self.assertIn("Clear sys.argv", buttons)
        buttons["Clear sys.argv"].invoke()
        self.assertEqual(app.argv.entries, [])
        self.assertEqual(app.argv_list.size(), 0)
        self.assertEqual(app.argv_summary_var.get(), "[]")
        app.add_argv_text("z")                      # still works afterwards
        self.assertEqual(app.argv.entries, ["z"])

    def test_empty_and_padded_arguments_are_shown_unambiguously(self):
        app = self.app
        app.add_argv_text("'' ' x '")
        self.assertEqual(list(app.argv_list.get(0, "end")), ["''", "' x '"])

    def test_run_passes_exactly_the_list(self):
        app, root = self.app, self.root
        path = self.write("show_argv.py", "import json, sys\nprint('ARGV=' + json.dumps(sys.argv[1:]))\n")
        app.open_path(path)
        app.add_argv_text("one 'two words'")
        app.add_argv_text("'' three")
        app.step_run()
        t0 = time.time()
        while app.proc is not None and time.time() - t0 < 30:
            root.update()
            time.sleep(0.02)
        root.update()
        out = app.out_text.get("1.0", "end-1c")
        self.assertIn('ARGV=["one", "two words", "", "three"]', out)
        self.assertIn("sys.argv[1:] = ['one', 'two words', '', 'three']", out)

    def test_run_without_arguments(self):
        app, root = self.app, self.root
        path = self.write("no_argv.py", "import sys\nprint('N=%d' % len(sys.argv[1:]))\n")
        app.open_path(path)
        app.step_run()
        t0 = time.time()
        while app.proc is not None and time.time() - t0 < 30:
            root.update()
            time.sleep(0.02)
        self.assertIn("N=0", app.out_text.get("1.0", "end-1c"))


class GuiSearchTest(GuiAppCase):
    SRC = "alpha beta\nAlpha gamma\nfoobar foo\n"

    def sel(self, widget=None):
        widget = widget or self.app.text
        r = widget.tag_ranges("sel")
        return (str(r[0]), str(r[1])) if r else None

    def ranges(self, tag, widget=None):
        return [str(i) for i in (widget or self.app.text).tag_ranges(tag)]

    def focus(self, widget):
        self.app._remember_search_pane(widget)

    # ---- the editor
    def test_find_next_previous_wrap_in_the_editor(self):
        app = self.app
        app.set_source(self.SRC)
        app.set_search(query="alpha")
        self.assertTrue(app.find())
        self.assertEqual(self.sel(), ("1.0", "1.5"))
        self.assertTrue(app.find())
        self.assertEqual(self.sel(), ("2.0", "2.5"))
        self.assertTrue(app.find())
        self.assertEqual(self.sel(), ("1.0", "1.5"))
        self.assertIn("wrapped", app.search_message)
        self.assertTrue(app.find(backwards=True))
        self.assertEqual(self.sel(), ("2.0", "2.5"))
        self.assertEqual(self.ranges(self.app_module.FIND_TAG), ["1.0", "1.5", "2.0", "2.5"])
        self.assertEqual(self.ranges(self.app_module.FIND_CUR_TAG), ["2.0", "2.5"])
        app.set_search(wrap=False)
        self.assertFalse(app.find())
        self.assertTrue(app.search_error)
        self.assertIn("not found", app.search_message)

    def test_modes_and_options(self):
        app = self.app
        app.set_source(self.SRC)
        app.set_search(query="alpha", match_case=True)
        app.find()
        self.assertEqual(self.sel(), ("1.0", "1.5"))
        app.find()
        self.assertEqual(self.sel(), ("1.0", "1.5"))           # "Alpha" does not match, wrapped to the same one
        app.set_search(query="foo", match_case=False, whole_word=True)
        app.text.mark_set("insert", "1.0")
        app.text.tag_remove("sel", "1.0", "end")
        app.find()
        self.assertEqual(self.sel(), ("3.7", "3.10"))           # "foobar" is not a whole word
        app.set_search(query=r"g\w+a", mode="regex", whole_word=False)
        app.text.tag_remove("sel", "1.0", "end")
        app.find()
        self.assertEqual(self.sel(), ("2.6", "2.11"))
        app.set_search(query="f*r", mode="wildcard")
        app.text.tag_remove("sel", "1.0", "end")
        app.text.mark_set("insert", "1.0")
        app.find()
        self.assertEqual(self.sel(), ("3.0", "3.6"))
        app.set_search(query="b.t", mode="text")                 # "." is literal in text mode
        self.assertFalse(app.find())

    def test_invalid_regex_is_reported_not_raised(self):
        app = self.app
        app.set_source(self.SRC)
        app.set_search(query="(", mode="regex")
        self.assertFalse(app.find())
        self.assertTrue(app.search_error)
        self.assertIn("invalid regular expression", app.search_message)
        self.assertEqual(self.ranges(self.app_module.FIND_TAG), [])
        self.assertEqual(app.replace_all_matches(), 0)
        self.assertEqual(app.source(), self.SRC)
        app.set_search(query="")
        self.assertFalse(app.find())

    # ---- the other panes
    def run_steps(self):
        app = self.app
        app.set_source(PIPE_SRC)
        app.step_to_python()
        app.step_ast()
        self.root.update()

    def test_search_in_to_python_and_ast_panes(self):
        app = self.app
        self.run_steps()
        for widget, query in ((app.tp_text, "__pipe__"), (app.ast_texts[0], "Module"), (app.ast_texts[1], "Call")):
            with self.subTest(pane=str(widget)):
                before = widget.get("1.0", "end-1c")
                self.focus(widget)
                self.assertEqual(app.search_target()[0], widget)
                app.set_search(query=query)
                self.assertTrue(app.find(), app.search_message)
                self.assertIsNotNone(self.sel(widget))
                self.assertTrue(self.ranges(self.app_module.FIND_TAG, widget))
                self.assertEqual(widget.get(*self.sel(widget)).lower(), query.lower())
                self.assertEqual(widget.get("1.0", "end-1c"), before)     # nothing was edited
        # the user source was not searched meanwhile
        self.assertIsNone(self.sel(app.text))

    def test_read_only_panes_stay_read_only_after_search(self):
        app = self.app
        self.run_steps()
        self.focus(app.tp_text)
        app.set_search(query="sorted")
        app.find()
        before = app.tp_text.get("1.0", "end-1c")
        self.assertFalse(app_readonly_key(app_module=self.app_module, keysym="x"))
        self.assertEqual(app.replace_all_matches(), 0)
        self.assertFalse(app.replace_current())
        self.assertEqual(app.tp_text.get("1.0", "end-1c"), before)
        self.assertEqual(app.tp_text.cget("undo") in (0, "0", False), True)

    def test_unsupported_panes_are_rejected(self):
        app = self.app
        self.run_steps()
        app._append_output("some output\n", "stdout")
        for widget in (app.out_text, app.error_text, app.tp_gutter):
            with self.subTest(pane=str(widget)):
                self.focus(widget)
                app.set_search(query="o")
                self.assertFalse(app.find())
                self.assertTrue(app.search_error)
                self.assertIn("not supported", app.search_message)
                self.assertFalse(app.open_find())
                self.assertIsNone(app.find_dialog)
                self.assertEqual(self.ranges(self.app_module.FIND_TAG, widget), [])
                self.assertEqual(app.replace_all_matches(), 0)
        self.assertEqual(app.status_var.get(), app.search_message)

    # ---- replace
    def test_replace_only_in_the_editor(self):
        app = self.app
        self.run_steps()
        src = app.source()
        for widget in (app.tp_text, app.ast_texts[0]):
            self.focus(widget)
            app.set_search(query="e", replacement="E")
            self.assertEqual(app.replace_all_matches(), 0)
            self.assertFalse(app.replace_current())
            self.assertIn("only in the user source", app.search_message)
            self.assertEqual(app.source(), src)
        self.focus(app.text)
        self.assertGreater(app.replace_all_matches(), 0)
        self.assertNotEqual(app.source(), src)

    def test_replace_current_then_next(self):
        app = self.app
        app.set_source("a1 a2 a3\n")
        app.set_search(query="a", replacement="bb")
        self.assertTrue(app.find())
        self.assertTrue(app.replace_current())
        self.assertEqual(app.source(), "bb1 a2 a3\n")
        self.assertEqual(self.sel(), ("1.4", "1.5"))            # the next "a" is selected
        self.assertTrue(app.replace_current())
        self.assertTrue(app.replace_current())
        self.assertEqual(app.source(), "bb1 bb2 bb3\n")
        self.assertFalse(app.replace_current())                 # nothing left: just a failed find
        self.assertEqual(app.source(), "bb1 bb2 bb3\n")

    def test_replace_without_matching_selection_only_finds(self):
        app = self.app
        app.set_source("x y x\n")
        app.set_search(query="x", replacement="Z")
        app.text.tag_add("sel", "1.1", "1.2")                   # selection is " ", not a match
        self.assertFalse(app.replace_current())
        self.assertEqual(app.source(), "x y x\n")
        self.assertEqual(self.sel(), ("1.4", "1.5"))

    def test_replace_all_is_one_undo_step_and_regex_templates(self):
        app = self.app
        app.set_source("a1 b2 c3\n")
        app.text.edit_reset()
        app.set_search(query=r"([a-z])(\d)", replacement=r"\2\1", mode="regex")
        self.assertEqual(app.replace_all_matches(), 3)
        self.assertEqual(app.source(), "1a 2b 3c\n")
        self.assertTrue(app.text.edit_modified())
        self.assertIn("*", self.root.title())
        app.text.edit_undo()
        self.assertEqual(app.source(), "a1 b2 c3\n")               # ONE undo restores everything
        app.set_search(query=r"\d", replacement=r"\9", mode="regex")
        self.assertEqual(app.replace_all_matches(), 0)           # bad template: error, text untouched
        self.assertIn("invalid replacement", app.search_message)
        self.assertEqual(app.source(), "a1 b2 c3\n")

    def test_replace_is_literal_outside_regex_mode(self):
        app = self.app
        app.set_source("a.b a.b\n")
        app.set_search(query=".", replacement=r"\1", mode="text")
        self.assertEqual(app.replace_all_matches(), 2)
        self.assertEqual(app.source(), "a\\1b a\\1b\n")

    def test_replace_updates_coloring_and_forgets_ast_failure(self):
        app, root = self.app, self.root
        app.set_source("x = 1\nprint(x)\n")
        app.update_coloring(force=True)
        app.set_search(query="print", replacement="len")
        app.replace_all_matches()
        self.assertIsNotNone(app._recolor_after)                 # recoloring is scheduled like after typing
        root.update()
        self.assertTrue(app.text.tag_ranges("BUILTIN"))          # len is a builtin: colored after the edit
        self.assertEqual(app.source(), "x = 1\nlen(x)\n")

    def test_replace_of_the_directive_line_recolors_with_the_new_module(self):
        app, root = self.app, self.root
        app.set_source(PIPE_SRC)
        root.update()
        app.set_search(query="syntax import syntax_import.examples.pipe", replacement="# no directive")
        self.assertEqual(app.replace_all_matches(), 1)
        app.update_coloring()                                    # what the scheduled callback does
        self.assertEqual(app._color_key[0], None)

    # ---- the window
    def test_dialog_follows_the_clicked_pane(self):
        app = self.app
        self.run_steps()
        self.focus(app.text)
        self.assertTrue(app.open_find(replace=True))
        d = app.find_dialog
        self.assertIsNotNone(d)
        self.assertFalse(d.replace_button.instate(["disabled"]))
        self.assertIn("user source", d.target_label.cget("text"))
        self.focus(app.tp_text)
        self.assertTrue(d.replace_button.instate(["disabled"]))
        self.assertTrue(d.replace_all_button.instate(["disabled"]))
        self.assertFalse(d.next_button.instate(["disabled"]))
        self.assertIn("To Python", d.target_label.cget("text"))
        self.focus(app.out_text)
        self.assertTrue(d.next_button.instate(["disabled"]))
        self.assertIn("not supported", d.target_label.cget("text"))
        self.focus(app.ast_texts[1])
        self.assertFalse(d.next_button.instate(["disabled"]))
        self.focus(app.text)
        self.assertFalse(d.replace_all_button.instate(["disabled"]))

    def test_dialog_fields_drive_the_search(self):
        app = self.app
        app.set_source(self.SRC)
        self.focus(app.text)
        app.open_find()
        d = app.find_dialog
        d.find_var.set("GAMMA")
        d.next_button.invoke()
        self.assertEqual(self.sel(), ("2.6", "2.11"))
        d.case_var.set(True)
        app.search_changed()
        self.assertEqual(self.ranges(self.app_module.FIND_TAG), [])
        self.assertIn("0 match", app.search_message)
        d.mode_var.set(search.MODE_LABELS["regex"])
        d.case_var.set(False)
        d.find_var.set("(")
        d.next_button.invoke()
        self.assertTrue(app.search_error)
        self.assertIn("invalid regular expression", d.message.cget("text"))
        d.find_var.set("^a")
        d.next_button.invoke()
        d.replace_var.set("Z")
        d.replace_all_button.invoke()
        self.assertEqual(app.source(), "Zlpha beta\nZlpha gamma\nfoobar foo\n")
        self.assertEqual(app.search_options.mode, "regex")

    def test_selection_prefills_the_query(self):
        app = self.app
        app.set_source(self.SRC)
        app.text.tag_add("sel", "3.0", "3.6")
        self.focus(app.text)
        app.open_find()
        self.assertEqual(app.find_dialog.find_var.get(), "foobar")

    def test_closing_the_window_clears_highlights(self):
        app = self.app
        app.set_source(self.SRC)
        app.set_search(query="a")
        app.open_find()
        self.assertTrue(self.ranges(self.app_module.FIND_TAG))
        app.find_dialog.close()
        self.assertIsNone(app.find_dialog)
        self.assertEqual(self.ranges(self.app_module.FIND_TAG), [])
        self.assertTrue(app.find())                              # the search still works without the window

    def test_key_handlers(self):
        app = self.app
        app.set_source(self.SRC)
        for widget in (app.text, app.tp_text, app.ast_texts[0], app.ast_texts[1], app.out_text, app.error_text,
                       app.tp_gutter):
            for seq in ("<Control-f>", "<Control-h>", "<F3>", "<Shift-F3>"):
                self.assertTrue(widget.bind(seq), (str(widget), seq))
        ev = types.SimpleNamespace(widget=app.tp_text)
        self.assertEqual(app._on_ctrl_f(ev), "break")
        self.assertIsNotNone(app.find_dialog)
        self.assertIn("To Python", app.find_dialog.target_label.cget("text"))
        app.close_find_dialog()
        self.assertEqual(app._on_ctrl_h(types.SimpleNamespace(widget=app.out_text)), "break")
        self.assertIsNone(app.find_dialog)                       # unsupported pane: message only
        self.assertIn("not supported", app.status_var.get())
        # F3 without a query opens the window; with a query it searches
        app._remember_search_pane(app.text)
        self.assertEqual(app._on_f3(types.SimpleNamespace(widget=app.text)), "break")
        self.assertIsNotNone(app.find_dialog)
        app.set_search(query="beta")
        app._on_f3(types.SimpleNamespace(widget=app.text))
        self.assertEqual(self.sel(), ("1.6", "1.10"))
        app._on_shift_f3(types.SimpleNamespace(widget=app.text))
        self.assertEqual(self.sel(), ("1.6", "1.10"))            # only one match: wraps to itself

    def test_reveal_selects_the_tab_of_the_found_pane(self):
        app = self.app
        self.run_steps()
        self.focus(app.ast_texts[1])
        app.notebook.select(app.syspath_tab)
        self.root.update()
        app.set_search(query="Call")
        self.assertTrue(app.find())
        self.assertEqual(app.notebook.select(), str(app.ast_tab))

    def test_destroy_with_open_dialogs_leaves_no_callbacks(self):
        app, root = self.app, self.root
        errors = []
        root.tk.createcommand("bgerror", lambda *msg: errors.append(msg))
        self.addCleanup(lambda: root.tk.call("rename", "bgerror", ""))   # the interpreter is shared
        app.set_source(self.SRC)
        app.set_search(query="a", replacement="b")
        app.open_find(replace=True)
        app.replace_all_matches()                                # schedules a recolorization
        interp = root.tk
        app.destroy()
        self.assertEqual(interp.splitlist(interp.call("after", "info")), ())
        pump_events(0.3)         # a timer that outlived the window would fire now
        self.assertEqual(errors, [])


def app_readonly_key(app_module, keysym):
    """Whether a plain key reaches a read-only pane."""
    return app_module.readonly_key_allowed(keysym, 0)


if __name__ == "__main__":
    unittest.main()
