"""macOS shortcuts: Command (not only Ctrl) copies, selects all, finds and replaces.

On macOS Tk reports the Command key as Mod1 (event state 0x8) -- on X11 / Windows that bit is Alt -- and
Option as Mod2 (0x10). These tests run everywhere: they make the application believe it runs on Aqua
(patching syntax_import.idle.app.is_aqua) and generate Command key events, which Tk delivers the same way
on every platform. Only the native menu key equivalents and the real clipboard of macOS cannot be checked
without a Mac."""

import types
import unittest
from unittest import mock

from .helpers import TempModulesMixin, new_window, offscreen

SRC = "alpha beta\nAlpha gamma\nfoobar foo\n"
COMMAND, OPTION = 0x8, 0x10


class ReadonlyKeyAquaTests(unittest.TestCase):
    def setUp(self):
        try:
            from syntax_import.idle.app import readonly_key_allowed
        except Exception as exc:  # noqa: BLE001
            self.skipTest("tkinter/idlelib not available: %s" % exc)
        self.allowed = readonly_key_allowed

    def test_command_copy_and_select_all_are_allowed_on_macos(self):
        for ks in ("c", "a", "C", "A", "Left", "Right", "Up", "Down", "Home", "End"):
            self.assertTrue(self.allowed(ks, COMMAND, True), ks)

    def test_command_editing_keys_are_blocked_on_macos(self):
        for ks in ("v", "x", "z", "y", "V", "X", "Z", "BackSpace", "Delete", "Return", "space"):
            self.assertFalse(self.allowed(ks, COMMAND, True), ks)

    def test_option_keys_on_macos(self):
        self.assertTrue(self.allowed("Left", OPTION, True))      # word navigation
        self.assertFalse(self.allowed("c", OPTION, True))
        self.assertFalse(self.allowed("a", OPTION, True))

    def test_ctrl_still_works_on_macos(self):
        self.assertTrue(self.allowed("c", 4, True))
        self.assertTrue(self.allowed("a", 4, True))
        self.assertFalse(self.allowed("v", 4, True))

    def test_other_platforms_are_unchanged(self):
        # on X11 / Windows 0x8 is Alt: Alt+C must stay blocked, it is no copy shortcut there
        self.assertFalse(self.allowed("c", COMMAND), "Alt+C")
        self.assertFalse(self.allowed("a", COMMAND), "Alt+A")
        self.assertTrue(self.allowed("c", 4))
        self.assertTrue(self.allowed("Left", COMMAND))   # (Alt+Left is allowed, as before)


class GuiMacShortcutsTest(TempModulesMixin):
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
        patcher = mock.patch.object(app_module, "is_aqua", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = app_module.IdleApp(self.root)
        self.root.update()
        self.app.set_source(SRC)
        self.root.update()

    def tearDown(self):
        try:
            self.app.close_find_dialog()
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def press(self, widget, sequence):
        widget.focus_force()
        self.root.update()
        widget.event_generate(sequence)
        self.root.update()

    def sel(self, widget):
        r = widget.tag_ranges("sel")
        return (str(r[0]), str(r[1])) if r else None

    def test_the_app_knows_it_runs_on_macos(self):
        self.assertTrue(self.app.aqua)

    def test_menu_accelerators_show_command(self):
        edit = self.app.root.nametowidget(self.root.cget("menu")).winfo_children()
        labels = []
        for menu in edit:
            for i in range(menu.index("end") + 1 if menu.index("end") is not None else 0):
                if menu.type(i) in ("command", "checkbutton"):
                    labels.append(menu.entrycget(i, "accelerator"))
        text = " ".join(labels)
        self.assertIn("Command+F", text)
        self.assertIn("Command+N", text)
        self.assertNotIn("Ctrl", text)
        self.assertIn("Option+Command+F", text)      # Replace (Cmd+H hides the application on macOS)

    def test_command_f_opens_find_in_every_searchable_pane(self):
        app = self.app
        for widget, tab in ((app.text, None), (app.tp_text, app.tp_tab), (app.ast_texts[0], app.ast_tab),
                            (app.ast_texts[1], app.ast_tab)):
            with self.subTest(widget=str(widget)):
                if tab is not None:
                    app.notebook.select(tab)        # a pane in a hidden tab cannot take the focus
                    self.root.update()
                self.press(widget, "<Command-f>")
                self.assertIsNotNone(app.find_dialog)
                self.assertIs(app.search_target()[0], widget)
                app.close_find_dialog()
                self.assertIsNone(app.find_dialog)

    def test_option_command_f_opens_replace(self):
        # Option+Command+F is bound on the editor and every searchable pane and opens the Replace window.
        # (Not driven with a generated <Option-Command-f> event: on a real Mac Tk does not deliver that
        # synthetic event to the binding -- the macOS CI run had it fail on every Python version.)
        app = self.app
        for widget in (app.text, app.tp_text, app.ast_texts[0], app.ast_texts[1]):
            for seq in ("<Option-Command-f>", "<Option-Command-F>"):
                self.assertTrue(widget.bind(seq), (str(widget), seq))
        for seq in ("<Option-Command-f>", "<Option-Command-F>"):
            self.assertTrue(self.root.bind(seq), seq)
        self.assertEqual(app._on_ctrl_h(types.SimpleNamespace(widget=app.text)), "break")
        self.assertIsNotNone(app.find_dialog)
        self.root.update()
        self.assertEqual(self.root.focus_get(), app.find_dialog.replace_entry)
        app.close_find_dialog()

    def test_command_g_finds_next_and_previous(self):
        app = self.app
        app.set_search(query="alpha")
        self.press(app.text, "<Command-g>")
        self.assertEqual(self.sel(app.text), ("1.0", "1.5"))
        self.press(app.text, "<Command-g>")
        self.assertEqual(self.sel(app.text), ("2.0", "2.5"))
        self.press(app.text, "<Command-G>")
        self.assertEqual(self.sel(app.text), ("1.0", "1.5"))

    def test_command_f_in_the_find_window_focuses_the_query(self):
        app = self.app
        self.press(app.text, "<Command-f>")
        dialog = app.find_dialog
        dialog.replace_entry.focus_force()
        self.root.update()
        dialog.replace_entry.event_generate("<Command-f>")
        self.root.update()
        self.assertEqual(self.root.focus_get(), dialog.find_entry)
        app.close_find_dialog()

    def test_command_keys_in_the_read_only_panes(self):
        app = self.app
        app.set_source("syntax import syntax_import.examples.pipe\nx = [3, 1, 2]\ny = x |> sorted\n")
        app.step_to_python()
        self.root.update()
        pane = app.tp_text
        app.notebook.select(app.tp_tab)
        self.root.update()
        before = pane.get("1.0", "end-1c")
        self.assertTrue(before)
        self.press(pane, "<Command-a>")
        self.assertEqual(self.sel(pane), ("1.0", pane.index("end-1c")))
        for seq in ("<Command-v>", "<Command-x>", "<Command-z>", "<Command-y>"):
            self.press(pane, seq)
        self.assertEqual(pane.get("1.0", "end-1c"), before)

    def test_command_c_in_the_output_pane_copies_the_selection_or_everything(self):
        app = self.app
        app.notebook.select(app.output_tab)
        self.root.update()
        app.out_text.insert("end", "hello\nworld\n", ("stdout",))
        self.press(app.out_text, "<Command-a>")
        self.assertEqual(self.sel(app.out_text), ("1.0", app.out_text.index("end-1c")))
        self.root.clipboard_clear()
        self.press(app.out_text, "<Command-c>")
        self.assertEqual(self.root.clipboard_get().replace("\r\n", "\n").rstrip("\n"), "hello\nworld")
        app.out_text.tag_remove("sel", "1.0", "end")
        self.root.clipboard_clear()
        self.press(app.out_text, "<Command-c>")           # nothing selected: the whole output
        self.assertEqual(self.root.clipboard_get().replace("\r\n", "\n").rstrip("\n"), "hello\nworld")

    def test_command_n_o_s_are_bound(self):
        for key in ("<Command-n>", "<Command-o>", "<Command-s>", "<Command-S>"):
            self.assertTrue(self.root.bind(key), key)


class GuiCommandBindingsFollowThePlatformTest(TempModulesMixin):
    """The Command bindings exist exactly where Command is the shortcut key (macOS): on X11 / Windows
    they would be Alt+key."""

    def test_bound_only_on_macos(self):
        try:
            import tkinter as tk
            root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        root.geometry(offscreen("800x600"))
        from syntax_import.idle import app as app_module
        app = app_module.IdleApp(root)
        try:
            root.update()
            system = str(root.tk.call("tk", "windowingsystem"))
            self.assertEqual(app.aqua, system == "aqua")
            if system == "win32":
                return      # Tk on Windows treats Command as Control: the same binding, nothing to tell apart
            for widget, keys in ((root, ("<Command-f>", "<Command-g>", "<Option-Command-f>")),
                                 (app.text, ("<Command-f>", "<Option-Command-f>")),
                                 (app.out_text, ("<Command-c>", "<Command-a>"))):
                for key in keys:
                    self.assertEqual(bool(widget.bind(key)), app.aqua, (str(widget), key))
        finally:
            app.text.edit_modified(False)
            app.destroy()


if __name__ == "__main__":
    unittest.main()
