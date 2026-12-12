"""The tkinter window of :mod:`syntax_import.idle` (modeled on IDLE's editor window).

Layout: a source editor (idlelib's Percolator + a ColorDelegator extended with the syntax
module's ``colorize_pattern``), a toolbar with the three steps and the argument line, and a
notebook with the panes "1. To Python", "2. AST", "3. Output" and "sys.path".
All non-GUI work is done by :mod:`syntax_import.idle.model`.
"""

import os
import queue
import subprocess
import sys
import threading
import codecs
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional

from idlelib.colorizer import ColorDelegator, color_config
from idlelib.config import idleConf
from idlelib.percolator import Percolator

from . import model

TITLE = "syntax_import IDLE"
# error highlight; not one of the colorizer's own tags, so recoloring does not remove it
ERROR_TAG = "SI_ERROR"
FILETYPES = [("Extended Python", "*.spy"), ("Python", "*.py *.pyw"), ("All files", "*")]

# colors for tags introduced by colorize_pattern that IDLE's theme does not define
EXTRA_TAG_COLORS = ["#b000b0", "#008080", "#b05a00", "#5050d0", "#a00030", "#307030"]
DIFF_COLORS = {"changed": "#fff2a8", "removed": "#ffd0d0", "added": "#d0f5d0"}
ANSI_COLORS = {
    "black": "#000000", "red": "#c00000", "green": "#007000", "yellow": "#906000",
    "blue": "#0030c0", "magenta": "#a000a0", "cyan": "#007080", "white": "#808080",
}


class SyntaxColorDelegator(ColorDelegator):
    """IDLE's ColorDelegator whose pattern can be extended by syntax modules.

    Without any extension it behaves exactly like idlelib's colorizer."""

    def __init__(self):
        self.group_to_tag: Dict[str, str] = {}
        self.extra_tags: List[str] = []
        ColorDelegator.__init__(self)
        prog, self.group_to_tag = model.build_colorizer_prog(model.ColorizeSpec())
        self.prog = prog

    def LoadTagDefs(self):
        ColorDelegator.LoadTagDefs(self)
        palette = iter(EXTRA_TAG_COLORS * 4)
        for tag in self.extra_tags:
            if tag not in self.tagdefs:
                self.tagdefs[tag] = {"foreground": next(palette), "background": None}

    def _add_tag(self, start, end, head, matched_group_name):
        tag = self.group_to_tag.get(matched_group_name, matched_group_name)
        self.tag_add(tag, "%s+%dc" % (head, start), "%s+%dc" % (head, end))

    def set_spec(self, spec: model.ColorizeSpec) -> None:
        """Install the patterns of :func:`model.collect_colorize_patterns` and recolor."""
        if self.delegate is not None:
            self.removecolors()
        self.prog, self.group_to_tag = model.build_colorizer_prog(spec)
        self.extra_tags = spec.extra_tags
        self.LoadTagDefs()
        if self.delegate is not None:
            self.config_colors()
            self.notify_range("1.0", "end")


def _scrolled_text(parent, **kw):
    frame = ttk.Frame(parent)
    text = tk.Text(frame, wrap="none", undo=True, **kw)
    ys = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    xs = ttk.Scrollbar(frame, orient="horizontal", command=text.xview)
    text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    text.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    return frame, text


def _font(root):
    try:
        return idleConf.GetFont(root, "main", "EditorWindow")
    except Exception:  # noqa: BLE001
        return ("Consolas" if os.name == "nt" else "TkFixedFont", 10)


class IdleApp:
    """The main window. ``IdleApp(root, path=None)`` builds everything inside ``root``."""

    def __init__(self, root: tk.Tk, path: Optional[str] = None):
        self.root = root
        self.path: Optional[str] = None
        self.sys_path = model.SysPathEntries()
        self.proc: Optional[subprocess.Popen] = None
        self.out_queue: "queue.Queue" = queue.Queue()
        self.ansi = {"stdout": model.AnsiParser(), "stderr": model.AnsiParser()}
        self._color_key = None
        self._recolor_after = None
        self._poll_after = None
        self._closed_streams = 0
        self.include_attributes = tk.BooleanVar(value=False)
        self.args_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready")
        self.hunks: List = []
        self._hunk_index = -1
        font = _font(root)

        root.title(TITLE)
        root.geometry("1100x800")
        self._build_menu()
        self._build_toolbar()

        paned = ttk.PanedWindow(root, orient="vertical")
        paned.pack(fill="both", expand=True)
        ed_frame, self.text = _scrolled_text(paned, font=font)
        paned.add(ed_frame, weight=3)
        color_config(self.text)
        self._config_error_tag(self.text)
        self.percolator = Percolator(self.text)
        self.colorizer = SyntaxColorDelegator()
        self.percolator.insertfilter(self.colorizer)

        self.notebook = ttk.Notebook(paned)
        paned.add(self.notebook, weight=2)
        self._build_to_python_tab(font)
        self._build_ast_tab(font)
        self._build_output_tab(font)
        self._build_syspath_tab()

        ttk.Label(root, textvariable=self.status_var, anchor="w", relief="sunken").pack(fill="x", side="bottom")
        self._bind_keys()
        root.protocol("WM_DELETE_WINDOW", self.close)
        if path:
            self.open_path(path)
        else:
            self._update_title()

    # ------------------------------------------------------------------ construction
    def _build_menu(self):
        menubar = tk.Menu(self.root)
        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="New", accelerator="Ctrl+N", command=self.new_file)
        m.add_command(label="Open...", accelerator="Ctrl+O", command=self.open_file)
        m.add_command(label="Save", accelerator="Ctrl+S", command=self.save)
        m.add_command(label="Save As...", accelerator="Ctrl+Shift+S", command=self.save_as)
        m.add_separator()
        m.add_command(label="Exit", command=self.close)
        menubar.add_cascade(label="File", menu=m)
        r = tk.Menu(menubar, tearoff=0)
        r.add_command(label="1. To Python", accelerator="F6", command=self.step_to_python)
        r.add_command(label="2. AST", accelerator="F7", command=self.step_ast)
        r.add_command(label="3. Run", accelerator="F5", command=self.step_run)
        r.add_command(label="Stop", command=self.stop)
        menubar.add_cascade(label="Run", menu=r)
        o = tk.Menu(menubar, tearoff=0)
        o.add_command(label="Add sys.path folder...", command=self.add_sys_path)
        o.add_command(label="Show sys.path list", command=lambda: self.notebook.select(self.syspath_tab))
        menubar.add_cascade(label="Options", menu=o)
        self.root.configure(menu=menubar)

    def _build_toolbar(self):
        bar = ttk.Frame(self.root, padding=(4, 4))
        bar.pack(fill="x")
        ttk.Button(bar, text="1. To Python", command=self.step_to_python).pack(side="left")
        ttk.Button(bar, text="2. AST", command=self.step_ast).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="3. Run", command=self.step_run).pack(side="left", padx=(4, 0))
        ttk.Button(bar, text="Stop", command=self.stop).pack(side="left", padx=(4, 12))
        ttk.Label(bar, text="sys.argv[1:]:").pack(side="left")
        self.args_entry = ttk.Entry(bar, textvariable=self.args_var, width=50)
        self.args_entry.pack(side="left", fill="x", expand=True, padx=(4, 12))
        ttk.Button(bar, text="Add sys.path folder...", command=self.add_sys_path).pack(side="left")

    def _readonly_text(self, parent, font):
        frame, text = _scrolled_text(parent, font=font)
        text.configure(state="disabled")
        return frame, text

    def _build_to_python_tab(self, font):
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="1. To Python")
        self.tp_info = ttk.Label(tab, text="Press F6 (1. To Python) to see the code produced by text_editor.")
        self.tp_info.pack(fill="x")
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        self.tp_gutter = tk.Text(body, width=11, font=font, state="disabled", background="#f0f0f0",
                                 takefocus=0, wrap="none")
        self.tp_text = tk.Text(body, wrap="none", font=font)
        ys = ttk.Scrollbar(body, orient="vertical", command=self._tp_yview)
        xs = ttk.Scrollbar(body, orient="horizontal", command=self.tp_text.xview)
        self.tp_text.configure(yscrollcommand=lambda a, b: (ys.set(a, b), self.tp_gutter.yview_moveto(a)),
                               xscrollcommand=xs.set)
        self.tp_gutter.grid(row=0, column=0, sticky="ns")
        self.tp_text.grid(row=0, column=1, sticky="nsew")
        ys.grid(row=0, column=2, sticky="ns")
        xs.grid(row=1, column=1, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        color_config(self.tp_text)
        self._config_error_tag(self.tp_text)
        # plain Python coloring of the running version, exactly idlelib's colorizer
        Percolator(self.tp_text).insertfilter(ColorDelegator())
        self.tp_text.configure(state="disabled")

    @staticmethod
    def _config_error_tag(text):
        try:
            cnf = idleConf.GetHighlight(idleConf.CurrentTheme(), "error")
        except Exception:  # noqa: BLE001
            cnf = {"background": "#ff7777"}
        text.tag_configure(ERROR_TAG, **cnf)
        text.tag_raise(ERROR_TAG)

    def _tp_yview(self, *args):
        self.tp_text.yview(*args)
        self.tp_gutter.yview(*args)

    def _build_ast_tab(self, font):
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="2. AST")
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Checkbutton(top, text="include line/column attributes", variable=self.include_attributes,
                        command=self.step_ast).pack(side="left")
        ttk.Button(top, text="Next difference", command=self.next_difference).pack(side="left", padx=8)
        self.ast_info = ttk.Label(top, text="Press F7 (2. AST) to compare the trees.")
        self.ast_info.pack(side="left", fill="x")
        panes = ttk.PanedWindow(tab, orient="horizontal")
        panes.pack(fill="both", expand=True)
        self.ast_texts = []
        for title in ("ast.parse(to-python code)", "after ast_editor"):
            f = ttk.Frame(panes)
            ttk.Label(f, text=title, anchor="center").pack(fill="x")
            sf, t = self._readonly_text(f, font)
            sf.pack(fill="both", expand=True)
            for tag, color in DIFF_COLORS.items():
                t.tag_configure(tag, background=color)
            t.tag_configure("current", background="#ffb84d")
            panes.add(f, weight=1)
            self.ast_texts.append(t)

    def _build_output_tab(self, font):
        tab = ttk.Frame(self.notebook)
        self.output_tab = tab
        self.notebook.add(tab, text="3. Output")
        sf, self.out_text = self._readonly_text(tab, font)
        sf.pack(fill="both", expand=True)
        theme = idleConf.CurrentTheme()
        for name in ("stdout", "stderr"):
            try:
                self.out_text.tag_configure(name, **idleConf.GetHighlight(theme, name))
            except Exception:  # noqa: BLE001
                pass
        self.out_text.tag_configure("info", foreground="#606060")
        self.out_text.tag_configure("ansi_bold", font=(font[0], font[1], "bold") if isinstance(font, tuple) else None)
        for color, value in ANSI_COLORS.items():
            self.out_text.tag_configure("ansi_" + color, foreground=value)
            self.out_text.tag_configure("ansi_bright_" + color, foreground=value)
        for tag in ["ansi_" + c for c in ANSI_COLORS] + ["ansi_bright_" + c for c in ANSI_COLORS]:
            self.out_text.tag_raise(tag)
        self.out_text.bind("<Double-Button-1>", self._goto_traceback_line)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Label(row, text="stdin:").pack(side="left")
        self.stdin_var = tk.StringVar()
        entry = ttk.Entry(row, textvariable=self.stdin_var)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.send_stdin())
        ttk.Button(row, text="Send line", command=self.send_stdin).pack(side="left")

    def _build_syspath_tab(self):
        tab = ttk.Frame(self.notebook, padding=4)
        self.syspath_tab = tab
        self.notebook.add(tab, text="sys.path")
        ttk.Label(tab, text="Extra sys.path folders (used by steps 1-3; the file's own folder is always "
                            "searched first). Folders can only be chosen with the folder dialog.").pack(fill="x")
        self.path_list = tk.Listbox(tab, height=6)
        self.path_list.pack(fill="both", expand=True)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Button(row, text="Add folder...", command=self.add_sys_path).pack(side="left")
        ttk.Button(row, text="Remove", command=self.remove_sys_path).pack(side="left", padx=4)
        ttk.Button(row, text="Up", command=lambda: self.move_sys_path(-1)).pack(side="left")
        ttk.Button(row, text="Down", command=lambda: self.move_sys_path(1)).pack(side="left", padx=4)

    def _bind_keys(self):
        r = self.root
        r.bind("<Control-n>", lambda e: self.new_file())
        r.bind("<Control-o>", lambda e: (self.open_file(), "break")[1])
        r.bind("<Control-s>", lambda e: self.save())
        r.bind("<Control-S>", lambda e: self.save_as())
        r.bind("<F5>", lambda e: self.step_run())
        r.bind("<F6>", lambda e: self.step_to_python())
        r.bind("<F7>", lambda e: self.step_ast())
        self.text.bind("<Tab>", self._tab)
        self.text.bind("<Return>", self._newline)
        self.text.bind("<<Modified>>", self._on_modified)
        self.text.bind("<KeyRelease>", self._on_key)
        self.text.bind("<ButtonRelease>", self._on_key)

    # ------------------------------------------------------------------ editing helpers
    def _tab(self, event):
        self.text.insert("insert", "    ")
        return "break"

    def _newline(self, event):
        line = self.text.get("insert linestart", "insert")
        indent = line[: len(line) - len(line.lstrip(" \t"))]
        if line.rstrip().endswith(":"):
            indent += "    "
        self.text.insert("insert", "\n" + indent)
        self.text.see("insert")
        return "break"

    def _on_key(self, event=None):
        line, col = self.text.index("insert").split(".")
        self.status_var.set("Ln %s, Col %s" % (line, col))
        if self._recolor_after is not None:
            self.root.after_cancel(self._recolor_after)
        self._recolor_after = self.root.after(500, self.update_coloring)

    def _on_modified(self, event=None):
        self._update_title()

    def source(self) -> str:
        return self.text.get("1.0", "end-1c")

    def filename(self) -> str:
        return self.path or model.UNTITLED

    def set_source(self, text: str) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.edit_reset()
        self.text.edit_modified(False)
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        self.update_coloring(force=True)
        self._update_title()

    def _update_title(self):
        name = os.path.basename(self.path) if self.path else "untitled"
        star = "*" if self.text.edit_modified() else ""
        where = " (%s)" % os.path.dirname(self.path) if self.path else ""
        self.root.title("%s%s%s - %s" % (star, name, where, TITLE))

    # ------------------------------------------------------------------ coloring
    def update_coloring(self, force: bool = False) -> None:
        """Re-read the directive; when it (or the sys.path list) changed, collect the module's
        colorize_pattern and recolor the editor."""
        self._recolor_after = None
        src = self.source()
        try:
            directive, _ = model.parse_directive(src, self.filename())
            name = directive.module_name if directive else None
        except Exception:  # noqa: BLE001
            name = None
        key = (name, tuple(self.sys_path))
        if key == self._color_key and not force:
            return
        self._color_key = key
        _, mods, err = model.syntax_modules_for_coloring(src, self.filename(), self.sys_path)
        spec = model.collect_colorize_patterns(mods)
        self.colorizer.set_spec(spec)
        if err:
            self.status_var.set("coloring: %s" % err)
        elif spec.errors:
            self.status_var.set("colorize_pattern problems: %s" % "; ".join(spec.errors))
        elif name:
            how = "with colorize_pattern of %s" % ", ".join(spec.sources) if spec.sources else \
                "%s has no colorize_pattern: plain Python coloring" % name
            self.status_var.set("syntax module %s (%s)" % (name, how))

    # ------------------------------------------------------------------ files
    def maybe_save(self) -> bool:
        """Ask about unsaved changes; False means "cancel"."""
        if not self.text.edit_modified():
            return True
        ans = messagebox.askyesnocancel(TITLE, "Save changes to %s?" % (self.path or "untitled"),
                                        parent=self.root)
        if ans is None:
            return False
        return self.save() if ans else True

    def new_file(self):
        if self.maybe_save():
            self.path = None
            self.set_source("")

    def open_file(self):
        if not self.maybe_save():
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=FILETYPES,
                                          initialdir=os.path.dirname(self.path) if self.path else None)
        if path:
            self.open_path(path)

    def open_path(self, path: str) -> None:
        with open(path, "rb") as f:
            data = f.read()
        self.path = os.path.abspath(path)
        self.set_source(model.core._decode(data))

    def save(self) -> bool:
        if not self.path:
            return self.save_as()
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(self.source())
        self.text.edit_modified(False)
        self._update_title()
        self.status_var.set("Saved %s" % self.path)
        self.update_coloring(force=True)
        return True

    def save_as(self) -> bool:
        path = filedialog.asksaveasfilename(parent=self.root, filetypes=FILETYPES, defaultextension=".spy",
                                            initialfile=os.path.basename(self.path) if self.path else "untitled.spy")
        if not path:
            return False
        self.path = os.path.abspath(path)
        return self.save()

    # ------------------------------------------------------------------ sys.path
    def _refresh_paths(self):
        self.path_list.delete(0, "end")
        for p in self.sys_path:
            self.path_list.insert("end", p)
        self.update_coloring()

    def add_sys_path(self):
        """The only way to add an entry: pick a folder in the file explorer dialog."""
        folder = filedialog.askdirectory(parent=self.root, mustexist=True, title="Add a folder to sys.path")
        if folder:
            self.add_sys_path_folder(folder)

    def add_sys_path_folder(self, folder: str) -> None:
        if not self.sys_path.add(folder):
            self.status_var.set("already on the list: %s" % folder)
        self._refresh_paths()
        self.notebook.select(self.syspath_tab)

    def remove_sys_path(self):
        for i in reversed(self.path_list.curselection()):
            self.sys_path.remove(self.path_list.get(i))
        self._refresh_paths()

    def move_sys_path(self, delta: int):
        sel = self.path_list.curselection()
        if sel:
            new = self.sys_path.move(sel[0], delta)
            self._refresh_paths()
            self.path_list.selection_set(new)

    # ------------------------------------------------------------------ steps
    def _show_error(self, exc: BaseException, where: str) -> None:
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        if isinstance(exc, SyntaxError) and exc.lineno and (exc.filename in (None, self.filename())):
            self.text.tag_add(ERROR_TAG, "%d.0" % exc.lineno, "%d.0 lineend+1c" % exc.lineno)
            self.text.see("%d.0" % exc.lineno)
            msg = "%s: %s (line %d)" % (type(exc).__name__, exc.msg, exc.lineno)
        else:
            msg = "%s: %s" % (type(exc).__name__, exc)
        self.status_var.set("%s failed - %s" % (where, msg))
        return msg

    @staticmethod
    def _set_text(widget: tk.Text, content: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", content)
        widget.configure(state="disabled")

    def step_to_python(self):
        """Step 1: show the Python code produced by the syntax module's text_editor."""
        self.notebook.select(0)
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        try:
            res = model.run_text_stage(self.source(), self.filename(), self.sys_path)
        except Exception as exc:  # noqa: BLE001
            msg = self._show_error(exc, "to python")
            self.tp_info.configure(text=msg)
            self._set_text(self.tp_text, "".join(traceback.format_exception_only(type(exc), exc)))
            self._set_text(self.tp_gutter, "")
            return None
        self._set_text(self.tp_text, res.new_text)
        self._set_text(self.tp_gutter, "\n".join("%4d <- %s" % (n, "" if o is None else o)
                                                 for n, o in res.mapping_rows()))
        info = ("no syntax import: plain Python" if res.directive is None else
                "text_editor of %s; left column: to-python line <- original line" % res.module_name)
        self.tp_text.tag_remove(ERROR_TAG, "1.0", "end")
        if res.parse_error is not None:
            err = res.parse_error
            info += " | ast.parse failed: %s (to-python line %s)" % (err.msg, err.lineno)
            if err.lineno:
                self.tp_text.tag_add(ERROR_TAG, "%d.0" % err.lineno, "%d.0 lineend+1c" % err.lineno)
                self.tp_text.see("%d.0" % err.lineno)
            if res.mapped_parse_error is not None:
                self._show_error(res.mapped_parse_error, "ast.parse")
        else:
            self.status_var.set("to python: %d lines" % len(res.new_text.splitlines()))
        self.tp_info.configure(text=info)
        return res

    def step_ast(self):
        """Step 2: ast.parse(to-python code) next to the tree after ast_editor."""
        self.notebook.select(1)
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        try:
            cmp = model.run_ast_stage(self.source(), self.filename(), self.sys_path,
                                      include_attributes=self.include_attributes.get())
        except Exception as exc:  # noqa: BLE001
            msg = self._show_error(exc, "AST")
            self.ast_info.configure(text=msg)
            for t in self.ast_texts:
                self._set_text(t, "")
            return None
        for t, dump, marks in ((self.ast_texts[0], cmp.before_dump, cmp.marks_before),
                               (self.ast_texts[1], cmp.after_dump, cmp.marks_after)):
            self._set_text(t, dump)
            for line, kind in marks.items():
                t.tag_add(kind, "%d.0" % line, "%d.0 lineend+1c" % line)
        self.hunks, self._hunk_index = cmp.hunks, -1
        if cmp.to_python.module is None:
            text = "no syntax import: nothing to compare"
        elif cmp.changed:
            text = "ast_editor of %s changed the tree (%d difference(s))" % (cmp.to_python.module_name, len(cmp.hunks))
        else:
            text = "ast_editor of %s left the tree unchanged" % cmp.to_python.module_name
        self.ast_info.configure(text=text)
        self.status_var.set(text)
        return cmp

    def next_difference(self):
        if not self.hunks:
            return
        self._hunk_index = (self._hunk_index + 1) % len(self.hunks)
        a, b = self.hunks[self._hunk_index]
        for t, line in zip(self.ast_texts, (a, b)):
            t.tag_remove("current", "1.0", "end")
            t.tag_add("current", "%d.0" % line, "%d.0 lineend+1c" % line)
            t.see("%d.0" % line)

    # ------------------------------------------------------------------ step 3: run
    def _append_output(self, data: str, stream: str) -> None:
        self.out_text.configure(state="normal")
        if stream == "info":
            self.out_text.insert("end", data, ("info",))
        else:
            for chunk, tags in self.ansi[stream].feed(data):
                self.out_text.insert("end", chunk, (stream,) + tags)
        self.out_text.see("end")
        self.out_text.configure(state="disabled")

    def step_run(self):
        """Step 3: save, then run the file in a subprocess (python -m syntax_import)."""
        if self.proc is not None and self.proc.poll() is None:
            if not messagebox.askokcancel(TITLE, "The program is still running. Stop it and restart?",
                                          parent=self.root):
                return
            self.stop()
        if self.text.edit_modified() or not self.path:
            if not messagebox.askokcancel(TITLE, "Source must be saved before running.\nOK to save?",
                                          parent=self.root):
                return
            if not self.save():
                return
        try:
            argv = model.split_args(self.args_var.get())
        except ValueError as exc:
            messagebox.showerror(TITLE, "Cannot parse the arguments: %s" % exc, parent=self.root)
            return
        cmd, env, cwd = model.build_run_command(self.path, argv, self.sys_path)
        self.notebook.select(self.output_tab)
        self.ansi = {"stdout": model.AnsiParser(), "stderr": model.AnsiParser()}
        self._closed_streams = 0
        self._append_output("\n=============== RUN %s  sys.argv[1:] = %r ===============\n"
                            % (self.path, argv), "info")
        try:
            self.proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, bufsize=0,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            self._append_output("cannot start %s: %s\n" % (cmd[0], exc), "info")
            self.proc = None
            return
        for stream in ("stdout", "stderr"):
            threading.Thread(target=self._reader, args=(self.proc, stream), daemon=True).start()
        self.status_var.set("running %s" % os.path.basename(self.path))
        self._poll()

    def _reader(self, proc, stream):
        pipe = getattr(proc, stream)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            data = pipe.read1(4096) if hasattr(pipe, "read1") else pipe.read(4096)
            if not data:
                break
            self.out_queue.put((proc, stream, decoder.decode(data)))
        tail = decoder.decode(b"", final=True)
        if tail:
            self.out_queue.put((proc, stream, tail))
        self.out_queue.put((proc, stream, None))

    def _poll(self):
        self._poll_after = None
        done = 0
        try:
            while True:
                proc, stream, data = self.out_queue.get_nowait()
                if data is None:
                    if proc is self.proc:
                        done += 1
                    continue
                self._append_output(data.replace("\r\n", "\n"), stream)
        except queue.Empty:
            pass
        proc = self.proc
        if proc is None:
            return
        self._closed_streams += done
        if self._closed_streams >= 2 and proc.poll() is not None:
            self._closed_streams = 0
            self._append_output("\n[process exited with code %s]\n" % proc.returncode, "info")
            self.status_var.set("finished with exit code %s" % proc.returncode)
            self.proc = None
            return
        self._poll_after = self.root.after(50, self._poll)

    def send_stdin(self):
        line = self.stdin_var.get()
        self.stdin_var.set("")
        if self.proc is None or self.proc.poll() is not None or self.proc.stdin is None:
            self.status_var.set("no running program to send input to")
            return
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            self._append_output(line + "\n", "info")
        except OSError as exc:
            self.status_var.set("cannot write to stdin: %s" % exc)

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self._append_output("\n[killed]\n", "info")

    def _goto_traceback_line(self, event):
        line = self.out_text.get("@%d,%d linestart" % (event.x, event.y), "@%d,%d lineend" % (event.x, event.y))
        loc = model.parse_traceback_location(line)
        if loc and self.path and os.path.normcase(os.path.abspath(loc[0])) == os.path.normcase(self.path):
            self.text.tag_remove("sel", "1.0", "end")
            self.text.tag_add("sel", "%d.0" % loc[1], "%d.0 lineend" % loc[1])
            self.text.mark_set("insert", "%d.0" % loc[1])
            self.text.see("insert")
            self.text.focus_set()
            return "break"
        return None

    # ------------------------------------------------------------------ closing
    def close(self):
        if not self.maybe_save():
            return
        self.destroy()

    def destroy(self):
        """Stop the program (if any), cancel timers and destroy the window without asking."""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
        for after in (self._poll_after, self._recolor_after):
            if after is not None:
                try:
                    self.root.after_cancel(after)
                except tk.TclError:
                    pass
        self.root.destroy()


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="syntax-import-idle",
                                     description="IDLE-like editor for syntax_import files.")
    parser.add_argument("file", nargs="?", help="file to open")
    ns = parser.parse_args(argv)
    root = tk.Tk()
    IdleApp(root, ns.file)
    root.mainloop()
    return 0
