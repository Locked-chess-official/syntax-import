"""The cursor position (Ln / Col) of the user source is shown in the status bar at every window size."""

import unittest

from .helpers import TempModulesMixin, new_window, offscreen

SRC = "alpha beta\ngamma delta\nsecond line\nlast\n"


class GuiCursorIndicatorTest(TempModulesMixin):
    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.tk = tk
            self.root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        from syntax_import.idle.app import IdleApp
        self.app = IdleApp(self.root)          # default size chosen by the app
        self.root.update()
        self.app.set_source(SRC)
        self.root.update()

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def resize(self, geometry):
        self.root.geometry(offscreen(geometry))
        self.root.update()
        self.root.update_idletasks()

    def assert_visible(self, widget, what):
        root = self.root
        self.assertTrue(widget.winfo_ismapped(), what + " is not mapped")
        self.assertGreaterEqual(widget.winfo_height(), widget.winfo_reqheight(), what + " is squeezed vertically")
        self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth() - 2, what + " is squeezed horizontally")
        top = widget.winfo_rooty() - root.winfo_rooty()
        left = widget.winfo_rootx() - root.winfo_rootx()
        self.assertGreaterEqual(top, 0, what)
        self.assertLessEqual(top + widget.winfo_height(), root.winfo_height(), what + " is below the window")
        self.assertGreaterEqual(left, 0, what)
        self.assertLessEqual(left + widget.winfo_width(), root.winfo_width(), what + " is right of the window")

    def check_sizes(self):
        app = self.app
        for geometry in (None, "717x480", "921x691", "1200x800", "1600x1100"):
            if geometry:
                self.resize(geometry)
            self.root.update()
            with self.subTest(size=geometry or "default", window="%dx%d" % (self.root.winfo_width(), self.root.winfo_height())):
                self.assert_visible(app.cursor_label, "cursor indicator")
                self.assert_visible(app.status_bar, "status message")
                self.assert_visible(app.status_frame, "status bar")
                self.assertTrue(app.cursor_var.get().startswith("Ln "))

    def test_indicator_visible_at_default_minimum_and_large_sizes(self):
        self.check_sizes()

    def test_indicator_is_at_the_bottom_right(self):
        app = self.app
        self.resize("921x691")
        bar, cur, msg = app.status_frame, app.cursor_label, app.status_bar
        self.assertGreaterEqual(bar.winfo_rooty() + bar.winfo_height(), self.root.winfo_rooty() + self.root.winfo_height() - 2)
        self.assertGreaterEqual(cur.winfo_rootx() + cur.winfo_width(), bar.winfo_rootx() + bar.winfo_width() - 2)
        self.assertLessEqual(msg.winfo_rootx() + msg.winfo_width(), cur.winfo_rootx() + 1)

    def test_indicator_follows_the_cursor(self):
        app, text = self.app, self.app.text
        text.mark_set("insert", "2.3")
        app._on_key()
        self.assertEqual(app.cursor_var.get(), "Ln 2, Col 3")
        text.mark_set("insert", "3.0")
        text.focus_force()
        self.root.update()
        text.event_generate("<KeyRelease-Right>")
        self.root.update()
        self.assertEqual(app.cursor_var.get(), "Ln 3, Col 0")
        text.mark_set("insert", "1.5")
        app._on_cursor_moved()
        self.assertEqual(app.cursor_var.get(), "Ln 1, Col 5")
        # moving the cursor does not overwrite the status message, and a status message does not hide it
        app.status_var.set("some status message")
        text.mark_set("insert", "4.2")
        app._on_key()
        self.assertEqual(app.cursor_var.get(), "Ln 4, Col 2")
        self.assertEqual(app.status_var.get(), "some status message")
        app.status_var.set("another message")
        self.assertEqual(app.cursor_var.get(), "Ln 4, Col 2")

    def test_indicator_updates_on_mouse_click(self):
        app, text = self.app, self.app.text
        self.resize("921x691")
        text.mark_set("insert", "1.0")
        app._on_key()
        self.assertEqual(app.cursor_var.get(), "Ln 1, Col 0")
        try:
            text.focus_force()
            self.root.update()
            box = text.bbox("3.4")
        except self.tk.TclError:
            box = None
        if not box:
            self.skipTest("the editor is not visible enough to click into")
        x, y, w, h = box
        text.event_generate("<ButtonPress-1>", x=x + 1, y=y + h // 2)
        text.event_generate("<ButtonRelease-1>", x=x + 1, y=y + h // 2)
        self.root.update()
        self.assertEqual(app.cursor_var.get().split(",")[0], "Ln 3")

    def test_indicator_reset_when_a_file_is_loaded(self):
        app = self.app
        app.text.mark_set("insert", "3.3")
        app._on_key()
        self.assertEqual(app.cursor_var.get(), "Ln 3, Col 3")
        app.set_source("x\n")
        line, col = app.text.index("insert").split(".")
        self.assertEqual(app.cursor_var.get(), "Ln %s, Col %s" % (line, col))
        self.assertNotEqual(app.cursor_var.get(), "Ln 3, Col 3")

    def test_long_status_message_wraps_in_a_narrow_window(self):
        app = self.app
        app.status_var.set("syntax module syntax_import.examples.pipe (with colorize_pattern of "
                           "syntax_import.examples.pipe) and some more text to make it long")
        self.resize("717x480")
        self.assert_visible(app.status_bar, "status message")
        self.assert_visible(app.cursor_label, "cursor indicator")
        self.assertGreaterEqual(app.status_bar.winfo_height(), app.status_bar.winfo_reqheight())
        narrow = (app.status_bar.winfo_width(), app.status_bar.winfo_reqheight())
        narrow_window = self.root.winfo_width()
        self.resize("1400x800")
        wide = (app.status_bar.winfo_width(), app.status_bar.winfo_reqheight())
        info = ("narrow: window %d, status width %d, requested height %d; wide: window %d, status width %d, "
                "requested height %d" % (narrow_window, narrow[0], narrow[1], self.root.winfo_width(), wide[0], wide[1]))
        # only if the window really became wider (a small screen may not allow 1400 px)
        if wide[0] > narrow[0]:
            self.assertLessEqual(wide[1], narrow[1], info)
        self.assertGreaterEqual(app.status_bar.winfo_height(), app.status_bar.winfo_reqheight(), info)
        self.assert_visible(app.cursor_label, "cursor indicator")
        # the wrapping itself, independent of the window manager: a smaller wraplength needs more lines
        bar = app.status_bar
        try:
            bar.configure(wraplength=900)
            few = bar.winfo_reqheight()
            bar.configure(wraplength=300)
            many = bar.winfo_reqheight()
        finally:
            self.root.update()
        self.assertGreater(many, few, "status message requested height at wraplength 300 (%d) vs 900 (%d)" % (many, few))


if __name__ == "__main__":
    unittest.main()
