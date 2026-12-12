"""The title / description labels inside the lower tabs wrap to the available width."""

import unittest

from .helpers import TempModulesMixin, new_window, offscreen

PIPE_SRC = "syntax import syntax_import.examples.pipe\nx = [3, 1, 2]\ny = x |> sorted\n"
UNLESS_BAD = "syntax import syntax_import.examples.unless\nunless x\n"


class GuiWrapTest(TempModulesMixin):
    def setUp(self):
        super().setUp()
        try:
            import tkinter as tk
            self.tk = tk
            self.root = new_window()
        except Exception as exc:  # noqa: BLE001
            self.skipTest("Tk not available: %s" % exc)
        self.root.geometry(offscreen("1200x800"))
        from syntax_import.idle.app import IdleApp, auto_wrap
        self.auto_wrap = auto_wrap
        self.app = IdleApp(self.root)
        self.root.update()

    def tearDown(self):
        try:
            self.app.text.edit_modified(False)
            self.app.destroy()
        except Exception:  # noqa: BLE001
            pass
        super().tearDown()

    def settle(self):
        """Run the event loop until the geometry stops changing. A <Configure> sets a new wraplength,
        which changes the label's height, which needs another layout pass: on macOS (Aqua) that takes
        more than one update() (a single pass left the label at the old height)."""
        import time
        previous = None
        for _ in range(40):
            self.root.update()
            self.root.update_idletasks()
            state = tuple((label.winfo_width(), label.winfo_height(), self.wraplength(label))
                          for label in self.labels().values())
            if state == previous:
                return
            previous = state
            time.sleep(0.02)

    def show(self, tab):
        self.app.notebook.select(tab)
        self.settle()

    def resize(self, geometry):
        self.root.geometry(offscreen(geometry))
        self.settle()

    def labels(self):
        app = self.app
        return {"sys.path description": app.syspath_info, "sys.argv description": app.argv_info,
                "To Python info": app.tp_info, "AST info": app.ast_info, "error title": app.error_title,
                "toolbar argv": app.argv_label}

    def wraplength(self, label):
        return int(float(label.cget("wraplength") or 0))

    def test_labels_are_left_justified_and_wrap(self):
        app = self.app
        for tab in (app.syspath_tab, app.argv_tab, app.ast_tab, app.tp_tab):
            self.show(tab)
        app.set_source(UNLESS_BAD)
        app.step_to_python()
        self.root.update()
        for name, label in self.labels().items():
            with self.subTest(label=name):
                self.assertEqual(str(label.cget("justify")), "left")
                self.assertGreater(self.wraplength(label), 0, "no wraplength set")

    def test_wraplength_follows_the_width(self):
        app = self.app
        for tab, label in ((app.syspath_tab, app.syspath_info), (app.argv_tab, app.argv_info),
                           (app.tp_tab, app.tp_info), (app.ast_tab, app.ast_info)):
            widths = {}
            for geometry in ("717x700", "1000x700", "1300x700"):
                self.resize(geometry)
                self.show(tab)
                widths[geometry] = (label.winfo_width(), self.wraplength(label))
            with self.subTest(label=str(label)):
                info = "; ".join("%s: label width %d, wraplength %d" % (g, w, l) for g, (w, l) in widths.items())
                for geometry, (width, wrap) in widths.items():
                    self.assertGreater(width, 1, geometry)
                    self.assertLessEqual(wrap, width, geometry)          # never wider than the label
                    self.assertGreaterEqual(wrap, width - 20, geometry)  # and uses (almost) all of it
                # a wider window gives a wider label, unless the screen / window manager does not let the
                # window become that wide (a 1024 px screen): then the widths are equal, which is fine
                order = ["717x700", "1000x700", "1300x700"]
                for small, big in zip(order, order[1:]):
                    if widths[big][0] > widths[small][0]:
                        self.assertLess(widths[small][1], widths[big][1], info)
                    else:
                        self.assertEqual(widths[small][1], widths[big][1], info)
                self.assertLessEqual(widths["717x700"][0], widths["1300x700"][0], info)

    def geometry_info(self, label):
        return ("window %dx%d (requested %s), label width %d, height %d, requested height %d, wraplength %d"
                % (self.root.winfo_width(), self.root.winfo_height(), self.root.geometry(), label.winfo_width(),
                   label.winfo_height(), label.winfo_reqheight(), self.wraplength(label)))

    def reqheight_at_wraplength(self, label, wraplength):
        """The height the label asks for with this wraplength, read before the event loop runs: the
        auto_wrap <Configure> handler puts the wraplength back to the label's real width as soon as it
        does. Independent of the window manager and of the screen size."""
        label.configure(wraplength=wraplength)
        return label.winfo_reqheight()

    def test_long_descriptions_wrap_to_several_lines_when_narrow(self):
        app = self.app
        # A text that is much longer than any width used here, so that it needs more lines when the
        # window is narrow whatever the platform's font is.
        long_text = " ".join("word%02d" % i for i in range(60))
        for tab, label in ((app.syspath_tab, app.syspath_info), (app.argv_tab, app.argv_info)):
            original = label.cget("text")
            label.configure(text=long_text)
            try:
                # 1. the wrapping itself, driven directly (no window manager involved)
                wide_req = self.reqheight_at_wraplength(label, 1200)
                narrow_req = self.reqheight_at_wraplength(label, 400)
                with self.subTest(label=str(label), check="wraplength"):
                    self.assertGreater(narrow_req, wide_req,
                                       "requested height at wraplength 400 (%d) is not above the one at 1200 (%d); %s"
                                       % (narrow_req, wide_req, self.geometry_info(label)))
                self.settle()

                # 2. through the window: only meaningful if the window manager really made the label
                #    narrower (a 1024 px wide screen cannot show a 1300 px wide window)
                self.resize("1300x700")
                self.show(tab)
                wide = (label.winfo_width(), self.wraplength(label), label.winfo_reqheight(), label.winfo_height())
                wide_info = self.geometry_info(label)
                self.resize("717x700")
                self.show(tab)
                narrow = (label.winfo_width(), self.wraplength(label), label.winfo_reqheight(), label.winfo_height())
                narrow_info = self.geometry_info(label)
                with self.subTest(label=str(label), check="window"):
                    if narrow[0] < wide[0]:
                        self.assertLess(narrow[1], wide[1], "wraplength did not follow the width: wide %s; narrow %s"
                                        % (wide_info, narrow_info))
                        # The requested height must be the one that belongs to the actual wraplength. It need
                        # not GROW: with the macOS font the 60-word text takes 4 lines at wraplength 956 and
                        # at 776 alike (both heights 68). So compare with the height obtained by setting that
                        # wraplength directly, and only require "not smaller when narrower".
                        self.assertGreaterEqual(narrow[2], wide[2], "requested height shrank when narrower: wide %s; narrow %s"
                                                % (wide_info, narrow_info))
                        for name, state, info in (("wide", wide, wide_info), ("narrow", narrow, narrow_info)):
                            expected = self.reqheight_at_wraplength(label, state[1])
                            self.assertEqual(state[2], expected,
                                             "%s: requested height %d differs from the %d the label asks for at "
                                             "wraplength %d set directly; %s" % (name, state[2], expected, state[1], info))
                        self.settle()
                        # (the shown height is not compared: it is limited by the space the tab has)
                    # the label shows all of its text (not clipped), whatever the width
                    self.assertGreaterEqual(narrow[3], narrow[2], "label is clipped: " + narrow_info)
                    self.assertLessEqual(label.winfo_rootx() + label.winfo_width(),
                                         self.root.winfo_rootx() + self.root.winfo_width(), narrow_info)
            finally:
                label.configure(text=original)
                self.settle()
        # the real descriptions are never clipped at the narrowest size either
        self.resize("717x700")
        for tab, label in ((app.syspath_tab, app.syspath_info), (app.argv_tab, app.argv_info)):
            self.show(tab)
            with self.subTest(label=str(label), text="real description"):
                self.assertGreaterEqual(label.winfo_height(), label.winfo_reqheight(), self.geometry_info(label))

    def test_hidden_tab_is_updated_when_it_is_shown_again(self):
        app = self.app
        self.show(app.syspath_tab)
        self.resize("717x700")
        self.show(app.argv_tab)
        self.resize("1200x700")            # resized while the sys.path tab is hidden
        self.show(app.syspath_tab)
        label = app.syspath_info
        self.assertLessEqual(self.wraplength(label), label.winfo_width())
        self.assertGreaterEqual(self.wraplength(label), label.winfo_width() - 20)

    def test_dynamic_messages_wrap_too(self):
        app = self.app
        self.resize("717x700")
        app.set_source(PIPE_SRC)
        app.step_to_python()
        self.show(app.tp_tab)
        self.assertIn("text_editor", app.tp_info.cget("text"))
        self.assertLessEqual(self.wraplength(app.tp_info), app.tp_info.winfo_width())
        app.step_ast()
        self.show(app.ast_tab)
        self.assertLessEqual(self.wraplength(app.ast_info), app.ast_info.winfo_width())
        self.assertGreaterEqual(app.ast_info.winfo_height(), app.ast_info.winfo_reqheight())
        app.set_source(UNLESS_BAD)
        app.step_to_python()
        self.root.update()
        self.assertTrue(app.error_view_shown)
        self.assertLessEqual(self.wraplength(app.error_title), app.error_title.winfo_width())

    def test_no_resize_loop(self):
        app = self.app
        self.resize("717x700")
        self.show(app.syspath_tab)
        count = {"n": 0}
        app.syspath_info.bind("<Configure>", lambda e: count.__setitem__("n", count["n"] + 1), add="+")
        for _ in range(40):
            self.root.update()
            self.root.after(5)
        self.assertEqual(count["n"], 0)
        before = (app.syspath_info.winfo_width(), app.syspath_info.winfo_height())
        for _ in range(10):
            self.root.update()
        self.assertEqual((app.syspath_info.winfo_width(), app.syspath_info.winfo_height()), before)

    def test_wrapping_labels_do_not_widen_the_window_or_its_minimum(self):
        app, root = self.app, self.root
        self.root.update()
        self.assertLessEqual(root.minsize()[0], app.toolbar.winfo_reqwidth() + 16)
        for name, label in self.labels().items():
            with self.subTest(label=name):
                self.assertLessEqual(label.winfo_reqwidth(), 60)   # requested width kept small
        # the toolbar still decides the minimum width and still fits a 1024x768 screen
        self.assertLessEqual(app.toolbar.winfo_reqwidth() + 16, int(1024 * 0.9))

    def test_auto_wrap_helper_on_a_plain_label(self):
        top = self.tk.Toplevel(self.root)
        top.geometry(offscreen("400x200"))
        label = self.tk.ttk.Label(top, text="word " * 60) if hasattr(self.tk, "ttk") else None
        if label is None:
            from tkinter import ttk
            label = ttk.Label(top, text="word " * 60)
        self.auto_wrap(label)
        label.pack(fill="x")
        top.update()
        self.assertEqual(self.wraplength(label), label.winfo_width() - 6)
        narrow = (label.winfo_width(), label.winfo_reqheight())
        top.geometry(offscreen("800x200"))
        top.update()
        self.assertEqual(self.wraplength(label), label.winfo_width() - 6)
        wide = (label.winfo_width(), label.winfo_reqheight())
        info = "narrow: width %d, requested height %d; wide: width %d, requested height %d" % (narrow + wide)
        # a wider label never needs more lines; it needs fewer only if the line count differs at all
        if wide[0] > narrow[0]:
            self.assertLessEqual(wide[1], narrow[1], info)
        top.geometry(offscreen("160x200"))         # narrow enough for more lines with any font
        top.update()
        self.assertGreater(label.winfo_reqheight(), wide[1], info + "; at 160 px: requested height %d" % label.winfo_reqheight())
        top.destroy()


if __name__ == "__main__":
    unittest.main()
