"""The tkinter window of :mod:`syntax_import.idle` (modeled on IDLE's editor window).

Layout: a source editor (idlelib's Percolator + a ColorDelegator extended with the syntax
module's ``colorize_pattern``), a toolbar (left: the six step buttons in 3 rows x 2 columns, middle:
the current ``sys.argv[1:]``, right: "Add sys.path folder..." above "Add sys.argv..."), and a
notebook with the panes "1. To Python", "2. AST", "3. Output", "sys.path" and "sys.argv", plus a
separate plain-red "Error" pane for failed transformations (it has no colorizer and never parses
its text). Find / Replace (Ctrl+F, F3, Shift+F3, Ctrl+H) searches the pane that was clicked last.
On macOS the shortcuts use Command instead of Ctrl (Option+Command+F replaces).
The lower display panes are read-only but copyable (see :func:`make_readonly_copyable`).
All non-GUI work is done by :mod:`syntax_import.idle.model`.
"""

import os
import queue
import re
import subprocess
import sys
import threading
import codecs
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple

from idlelib.colorizer import ColorDelegator, color_config
from idlelib.config import idleConf
from idlelib.percolator import Percolator

from . import model, search
from .client import WorkerSession
from .dialogs import CommandLineDialog, FindDialog
from .protocol import ErrorData

TITLE = "syntax_import IDLE"
# error highlight; not one of the colorizer's own tags, so recoloring does not remove it
ERROR_TAG = "SI_ERROR"
TP_AST_ERROR_TAG = "SI_TP_AST_ERROR"   # step-2 error lines in the To Python pane
FIND_TAG = "SI_FIND"                   # every match of the current search
FIND_CUR_TAG = "SI_FIND_CURRENT"       # the match that was just found
FIND_COLORS = {FIND_TAG: "#c8e1ff", FIND_CUR_TAG: "#ff9632"}
FILETYPES = [("Extended Python", "*.spy"), ("Python", "*.py *.pyw"), ("All files", "*")]

# colors for tags introduced by colorize_pattern that IDLE's theme does not define
EXTRA_TAG_COLORS = ["#b000b0", "#008080", "#b05a00", "#5050d0", "#a00030", "#307030"]
DIFF_COLORS = {"changed": "#fff2a8", "removed": "#ffd0d0", "added": "#d0f5d0"}
ERROR_FG = "#c00000"   # color of the text in the transformation-error pane
LOCKED_PREFIX = "[startup config] "   # how a locked sys.path entry (from <name>_syntax_prepare.json) is listed
LOCKED_FG = "#555555"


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

    if not hasattr(ColorDelegator, "_add_tag"):
        # idlelib before Python 3.10 has no _add_tag / prog_group_name_to_tag: recolorize_main() tags
        # the text with the name of the matched group itself, so map group names to tags here
        def tag_add(self, tagName, *args):
            return self.delegate.tag_add(self.group_to_tag.get(tagName, tagName), *args)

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


# keys that never modify text: navigation, selection, modifiers
_NAV_KEYS = {
    "Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next", "Begin",
    "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Caps_Lock", "Num_Lock",
    "Escape", "Tab", "ISO_Left_Tab", "Menu", "App",
}
_CTRL_ALLOWED = {"c", "a", "C", "A", "Insert"}   # copy / select all (upper case: Shift or Caps Lock)
_CTRL_NAV = {"Left", "Right", "Up", "Down", "Home", "End", "Prior", "Next"}


_CMD_ALLOWED = {"c", "a", "C", "A"}   # macOS: Command+C / Command+A


def is_aqua(widget) -> bool:
    """True when Tk draws with macOS's native toolkit (Aqua): there the Command key is the usual
    shortcut modifier, as Ctrl is on Windows and X11."""
    try:
        return str(widget.tk.call("tk", "windowingsystem")) == "aqua"
    except tk.TclError:
        return False


def readonly_key_allowed(keysym: str, state: int, aqua: bool = False) -> bool:
    """Whether a key press may reach a read-only-but-copyable Text widget.

    Navigation and selection keys are allowed, Ctrl+C / Ctrl+Insert (copy) and Ctrl+A (select all)
    too (Command+C / Command+A on macOS); everything that would insert, delete, cut, paste or undo
    is blocked.

    The event state's modifier bits differ: on X11 / Windows Mod1 (0x8) is Alt; on macOS (``aqua``)
    Mod1 is the Command key and Mod2 (0x10) is Option."""
    ctrl = bool(state & 0x4)
    if aqua:
        command = bool(state & 0x8)
        alt = bool(state & 0x10)
        if command:
            return keysym in _CMD_ALLOWED or keysym in _CTRL_NAV
    else:
        command = False
        alt = bool(state & (0x8 | 0x20000))
    if ctrl:
        return keysym in _CTRL_ALLOWED or keysym in _CTRL_NAV
    if alt:
        return keysym in _NAV_KEYS
    if keysym in _NAV_KEYS or keysym in _CTRL_NAV or keysym.startswith("F"):
        return True
    return False


def make_readonly_copyable(text: tk.Text) -> tk.Text:
    """Make a Text widget read-only but copyable: the text stays selectable, Ctrl+C / right-click
    Copy / Select All and keyboard navigation work, typing, paste, cut, delete and undo do not.

    The widget keeps state "normal" (a "disabled" widget cannot take focus or move the cursor with
    the keyboard); edits are blocked at the event level instead."""
    text.configure(state="normal", undo=False, takefocus=1)
    aqua = is_aqua(text)

    def on_key(event):
        return None if readonly_key_allowed(event.keysym, event.state, aqua) else "break"

    text.bind("<Key>", on_key)

    def on_select_all(event):
        # Tk's own Ctrl+A is "beginning of line" on X11 (emacs style); the panes select everything
        select_all(event.widget)
        return "break"

    text.bind("<Control-a>", on_select_all)
    text.bind("<Control-A>", on_select_all)
    if aqua:
        text.bind("<Command-a>", on_select_all)
        text.bind("<Command-A>", on_select_all)
    blocked: Tuple[str, ...] = ("<<Paste>>", "<<Cut>>", "<<Clear>>", "<<PasteSelection>>", "<Control-v>", "<Control-V>",
                "<Control-x>", "<Control-X>", "<Shift-Insert>", "<Shift-Delete>", "<Control-z>", "<Control-Z>",
                "<Control-y>", "<Button-2>")
    if aqua:
        blocked += ("<Command-v>", "<Command-V>", "<Command-x>", "<Command-X>", "<Command-z>", "<Command-Z>",
                    "<Command-y>", "<Command-Y>")
    for seq in blocked:
        text.bind(seq, lambda e: "break")

    menu = tk.Menu(text, tearoff=0)
    menu.add_command(label="Copy", command=lambda: text.event_generate("<<Copy>>"))
    menu.add_command(label="Select All", command=lambda: select_all(text))

    def popup(event):
        text.focus_set()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    text.bind("<Button-3>", popup)
    text._readonly_menu = menu  # type: ignore[attr-defined]  # keep a reference
    # Tk 9 draws no selection in a Text that does not have the keyboard focus
    # (inactiveselectbackground defaults to ""), so a selection vanishes as soon as focus moves
    # elsewhere, e.g. to the editor. Keep it visible.
    try:
        text.configure(inactiveselectbackground=text.cget("selectbackground"))
    except tk.TclError:   # Tk < 8.6.something has no such option
        pass
    return text


def select_all(text: tk.Text) -> None:
    text.tag_add("sel", "1.0", "end-1c")
    text.mark_set("insert", "1.0")


def _font(root):
    try:
        return idleConf.GetFont(root, "main", "EditorWindow")
    except Exception:  # noqa: BLE001
        return ("Consolas" if os.name == "nt" else "TkFixedFont", 10)


def auto_wrap(label, padding: int = 6, target=None):
    """Make a ``ttk.Label`` wrap its text to the width it is given, so it is never clipped when the
    window (or its pane) is narrow or resized.

    The label's ``wraplength`` follows its own width (or the width of ``target``);
    it is updated on ``<Configure>``. Only a change of the WIDTH is acted on, and only when the new
    wraplength differs from the current one, so the height change that wrapping causes cannot start a
    resize loop. A label that is not mapped (its tab is hidden) is left alone until it is shown.
    The label's requested width is kept small (``width=1``) so that its text never widens the
    window's requested size or the minimum size. ``padding`` is subtracted for the label's own
    padding / border."""
    label.configure(justify="left", width=1)
    watched = label if target is None else target

    def on_configure(event, _label=label):
        if event.width <= 1:
            return
        try:
            width = event.width - padding
            if target is not None:
                width = target.winfo_width() - _label.winfo_x() - padding
            width = max(width, 40)
            if int(float(_label.cget("wraplength") or 0)) != width:
                _label.configure(wraplength=width)
        except (tk.TclError, ValueError):
            pass

    watched.bind("<Configure>", on_configure, add="+")
    return label


class IdleApp:
    """The main window. ``IdleApp(root, path=None)`` builds everything inside ``root``."""

    def __init__(self, root: tk.Tk, path: Optional[str] = None):
        self.root = root
        self.aqua = is_aqua(root)       # macOS: Command replaces Ctrl in the shortcuts
        self.path: Optional[str] = None
        self.sys_path = model.SysPathEntries()
        self.proc: Optional[subprocess.Popen] = None
        self.out_queue: "queue.Queue" = queue.Queue()
        self.strip_ansi = {"stdout": model.AnsiStripper(), "stderr": model.AnsiStripper()}
        self.current_error: Optional[ErrorData] = None
        # step 2 failed although step 1 succeeded: (source, step-2 error, to-python data)
        self._ast_failure: Optional[tuple] = None
        # syntax modules are imported and run only in this worker process, never in the GUI process
        self.worker = WorkerSession()
        self._color_generation = -1
        self.error_view_shown = False
        self._color_key: Optional[Tuple[Optional[str], Tuple[str, ...]]] = None   # what the coloring was last computed for
        self._recolor_after: Optional[str] = None     # id of the pending root.after() callbacks
        self._poll_after: Optional[str] = None
        self._closed_streams = 0
        self.include_attributes = tk.BooleanVar(value=False)
        self.argv = model.ArgvEntries()                # the final sys.argv[1:] of step 3
        self.argv_summary_var = tk.StringVar()
        self.active_dialog: Optional[CommandLineDialog] = None   # the open "Add sys.argv" prompt
        self.find_dialog: Optional[FindDialog] = None
        self.search_query = ""
        self.search_replacement = ""
        self.search_options = search.SearchOptions()
        self.search_message = ""
        self.search_error = False
        self._search_panes: Dict[tk.Text, tuple] = {}
        self._search_widget: Optional[tk.Text] = None   # the pane that was clicked / focused last
        self.status_var = tk.StringVar(value="Ready")
        self.cursor_var = tk.StringVar(value="Ln 1, Col 0")   # cursor position in the user source
        self.auto_hide_var = tk.BooleanVar(value=True)     # errors hide the normal lower panes
        self.error_view_var = tk.BooleanVar(value=False)   # the error pane is currently shown
        self.hunks: List = []
        self._hunk_index = -1
        font = _font(root)

        root.title(TITLE)
        self._build_menu()
        self._build_toolbar()
        self._size_window()

        # The status bar is packed BEFORE the expanding PanedWindow: the packer gives space to the
        # widgets in packing order, and the PanedWindow asks for more height (about 890 px) than a
        # default-size window has, so a status bar packed after it got no space and stayed invisible
        # unless the window was nearly as tall as the screen.
        self._build_status_bar()

        paned = ttk.PanedWindow(root, orient="vertical")
        paned.pack(fill="both", expand=True)
        ed_frame, self.text = _scrolled_text(paned, font=font)
        paned.add(ed_frame, weight=3)
        color_config(self.text)
        self._config_error_tag(self.text)
        self.percolator = Percolator(self.text)
        self.colorizer = SyntaxColorDelegator()
        self.percolator.insertfilter(self.colorizer)

        self.lower = ttk.Frame(paned)
        paned.add(self.lower, weight=2)
        self.notebook = ttk.Notebook(self.lower)
        self.notebook.pack(fill="both", expand=True)
        self._build_to_python_tab(font)
        self._build_ast_tab(font)
        self._build_output_tab(font)
        self._build_syspath_tab()
        self._build_argv_tab()
        self._build_error_pane(font)
        self._setup_search()

        self._bind_keys()
        root.protocol("WM_DELETE_WINDOW", self.close)
        if path:
            self.open_path(path)
        else:
            self._update_title()

    def _size_window(self) -> None:
        """Initial size: large enough for the whole toolbar (every button and the argv box), about
        1200x800, but at most 90% of the screen, centered. The minimum size keeps the toolbar
        from being squeezed out of the window."""
        root = self.root
        root.update_idletasks()
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        need_w = self.toolbar.winfo_reqwidth() + 16
        w = min(max(1200, need_w), int(sw * 0.9))
        h = min(800, int(sh * 0.9))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)
        root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        root.minsize(min(need_w, int(sw * 0.9)), min(480, int(sh * 0.9)))

    def _build_status_bar(self):
        """Bottom bar: the status message on the left, the cursor position (Ln / Col) of the user
        source in a fixed field on the right, so neither hides the other."""
        bar = ttk.Frame(self.root)
        bar.pack(fill="x", side="bottom")
        self.status_frame = bar
        self.cursor_label = ttk.Label(bar, textvariable=self.cursor_var, anchor="e", relief="sunken",
                                      width=16, padding=(4, 0))
        self.cursor_label.pack(side="right", fill="y")
        self.status_bar = ttk.Label(bar, textvariable=self.status_var, anchor="w", relief="sunken", width=1)
        self.status_bar.pack(side="left", fill="both", expand=True)
        auto_wrap(self.status_bar)      # a long message wraps instead of being cut off in a narrow window

    def _update_cursor_position(self) -> None:
        line, col = self.text.index("insert").split(".")
        self.cursor_var.set("Ln %s, Col %s" % (line, col))

    # ------------------------------------------------------------------ construction
    def _accel(self, text: str, mac: Optional[str] = None) -> str:
        """Accelerator text for a menu entry: Ctrl is shown as Command on macOS (``mac`` overrides the
        text there; Cmd+H hides the application on macOS, so Replace uses Option+Command+F)."""
        if not self.aqua:
            return text
        return (mac or text).replace("Ctrl", "Command")

    def _build_menu(self):
        menubar = tk.Menu(self.root)
        m = tk.Menu(menubar, tearoff=0)
        m.add_command(label="New", accelerator=self._accel("Ctrl+N"), command=self.new_file)
        m.add_command(label="Open...", accelerator=self._accel("Ctrl+O"), command=self.open_file)
        m.add_command(label="Save", accelerator=self._accel("Ctrl+S"), command=self.save)
        m.add_command(label="Save As...", accelerator=self._accel("Ctrl+Shift+S"), command=self.save_as)
        m.add_separator()
        m.add_command(label="Exit", command=self.close)
        menubar.add_cascade(label="File", menu=m)
        r = tk.Menu(menubar, tearoff=0)
        r.add_command(label="1. To Python", accelerator="F6", command=self.step_to_python)
        r.add_command(label="2. AST", accelerator="F7", command=self.step_ast)
        r.add_command(label="3. Run", accelerator="F5", command=self.step_run)
        r.add_command(label="Stop", command=self.stop)
        r.add_separator()
        r.add_command(label="Clear cache", accelerator="F9", command=self.clear_cache)
        menubar.add_cascade(label="Run", menu=r)
        e = tk.Menu(menubar, tearoff=0)
        e.add_command(label="Find...", accelerator=self._accel("Ctrl+F"), command=lambda: self.open_find())
        e.add_command(label="Find next", accelerator=self._accel("F3", "Ctrl+G"), command=lambda: self.find(backwards=False, open_if_empty=True))
        e.add_command(label="Find previous", accelerator=self._accel("Shift+F3", "Ctrl+Shift+G"),
                      command=lambda: self.find(backwards=True, open_if_empty=True))
        e.add_command(label="Replace...", accelerator=self._accel("Ctrl+H", "Option+Ctrl+F"), command=lambda: self.open_find(replace=True))
        menubar.add_cascade(label="Edit", menu=e)
        o = tk.Menu(menubar, tearoff=0)
        o.add_command(label="Add sys.path folder...", command=self.add_sys_path)
        o.add_command(label="Show sys.path list", command=lambda: self.notebook.select(self.syspath_tab))
        o.add_separator()
        o.add_command(label="Add sys.argv...", command=self.add_sys_argv)
        o.add_command(label="Clear sys.argv", command=self.clear_sys_argv)
        o.add_command(label="Show sys.argv list", command=lambda: self.notebook.select(self.argv_tab))
        menubar.add_cascade(label="Options", menu=o)
        v = tk.Menu(menubar, tearoff=0)
        v.add_checkbutton(label="Show error view", accelerator="F8", variable=self.error_view_var,
                          command=self.toggle_error_view)
        v.add_checkbutton(label="Errors hide the normal panes", variable=self.auto_hide_var)
        menubar.add_cascade(label="View", menu=v)
        self.view_menu = v
        self.root.configure(menu=menubar)

    def _build_toolbar(self):
        """Left: the six step buttons in a 3 x 2 grid; middle: the current sys.argv[1:]; right: the
        two "add" buttons stacked vertically."""
        bar = ttk.Frame(self.root, padding=(4, 4))
        bar.pack(fill="x")
        self.toolbar = bar
        steps = ttk.Frame(bar)
        steps.pack(side="left")
        self.steps_frame = steps
        spec = [("1. To Python", self.step_to_python), ("2. AST", self.step_ast),
                ("3. Run", self.step_run), ("Stop", self.stop),
                ("Show error", self.toggle_error_view), ("Clear cache", self.clear_cache)]
        self.step_buttons = {}
        for n, (label, command) in enumerate(spec):
            b = ttk.Button(steps, text=label, command=command, width=13)
            b.grid(row=n // 2, column=n % 2, sticky="ew", padx=2, pady=2)
            self.step_buttons[label] = b
        self.error_button = self.step_buttons["Show error"]
        self.error_button.configure(state="disabled")
        side = ttk.Frame(bar)
        side.pack(side="right")
        self.side_frame = side
        self.add_path_button = ttk.Button(side, text="Add sys.path folder...", command=self.add_sys_path, width=21)
        self.add_path_button.grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self.add_argv_button = ttk.Button(side, text="Add sys.argv...", command=self.add_sys_argv, width=21)
        self.add_argv_button.grid(row=1, column=0, sticky="ew", padx=2, pady=2)
        mid = ttk.Frame(bar)
        mid.pack(side="left", fill="both", expand=True, padx=10)
        self.argv_frame = mid
        ttk.Label(mid, text="sys.argv[1:]  (Options > Add sys.argv...)").pack(anchor="w")
        self.argv_label = ttk.Label(mid, textvariable=self.argv_summary_var, anchor="nw",
                                    relief="sunken", padding=(3, 2))
        auto_wrap(self.argv_label, padding=14)
        self.argv_label.pack(fill="both", expand=True, pady=(2, 0))
        self._update_argv_summary()

    def _readonly_text(self, parent, font):
        frame, text = _scrolled_text(parent, font=font)
        make_readonly_copyable(text)
        return frame, text

    def _build_to_python_tab(self, font):
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="1. To Python")
        self.tp_tab = tab
        self.tp_info = ttk.Label(tab, text="Press F6 (1. To Python) to see the code produced by text_editor.")
        auto_wrap(self.tp_info)
        self.tp_info.pack(fill="x")
        body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        self.tp_gutter = tk.Text(body, width=11, font=font, background="#f0f0f0", wrap="none")
        make_readonly_copyable(self.tp_gutter)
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
        self.tp_text.tag_configure(TP_AST_ERROR_TAG, background=self.TP_ERROR_BG)
        self.tp_text.tag_raise(TP_AST_ERROR_TAG)
        self.tp_text.tag_raise("sel")          # a selection stays visible over the red lines
        self.tp_percolator = Percolator(self.tp_text)
        self.tp_colorizer = ColorDelegator()
        self.tp_percolator.insertfilter(self.tp_colorizer)
        make_readonly_copyable(self.tp_text)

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
        self.ast_tab = tab
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Checkbutton(top, text="include line/column attributes", variable=self.include_attributes,
                        command=self.step_ast).pack(side="left")
        ttk.Button(top, text="Next difference", command=self.next_difference).pack(side="left", padx=8)
        self.ast_info = ttk.Label(top, text="Press F7 (2. AST) to compare the trees.")
        self.ast_info.pack(side="left", fill="both", expand=True)
        auto_wrap(self.ast_info)
        panes = ttk.PanedWindow(tab, orient="horizontal")
        panes.pack(fill="both", expand=True)
        self.ast_texts = []
        for title in ("ast.parse(to-python code)", "after ast_editor"):
            f = ttk.Frame(panes)
            auto_wrap(ttk.Label(f, text=title, anchor="center")).pack(fill="x")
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
        # IDLE's stdout/stderr highlights set a background (#ffffff), and these tags are above the
        # "sel" tag, so they painted over the selection: a drag selected the text (sel was set) but
        # nothing was highlighted on stdout / stderr / traceback lines. Keep "sel" on top.
        self.out_text.tag_raise("sel")
        self.out_text.bind("<Double-Button-1>", self._goto_traceback_line)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Label(row, text="stdin:").pack(side="left")
        self.stdin_var = tk.StringVar()
        entry = ttk.Entry(row, textvariable=self.stdin_var)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.send_stdin())
        ttk.Button(row, text="Send line", command=self.send_stdin).pack(side="left")
        ttk.Button(row, text="Copy all output", command=self.copy_all_output).pack(side="left", padx=(8, 0))
        out = self.out_text
        # Copy with nothing selected copies the whole output (stdout + stderr, in order)
        out.bind("<<Copy>>", self._copy_output)
        for seq in ("<Control-c>", "<Control-C>", "<Control-Shift-C>", "<Control-Insert>"):
            out.bind(seq, self._copy_output)
        if self.aqua:
            for seq in ("<Command-c>", "<Command-C>"):
                out.bind(seq, self._copy_output)
        menu = out._readonly_menu
        menu.add_command(label="Copy all output", command=self.copy_all_output)

    def _build_error_pane(self, font):
        """A dedicated pane for transformation errors: plain red text, no colorizer / Percolator,
        nothing ever parses or colors its content. Read-only but copyable."""
        pane = ttk.Frame(self.lower)
        self.error_pane = pane
        top = ttk.Frame(pane)
        top.pack(fill="x")
        self.error_title = ttk.Label(top, text="Transformation error", foreground=ERROR_FG)
        self.error_title.pack(side="left", fill="both", expand=True)
        auto_wrap(self.error_title)
        ttk.Button(top, text="Back to normal view (F8)", command=self.show_normal_view).pack(side="right")
        sf, self.error_text = self._readonly_text(pane, font)
        sf.pack(fill="both", expand=True)
        self.error_text.configure(foreground=ERROR_FG, wrap="word")

    # ------------------------------------------------------------------ error view
    def _set_error_view(self, show: bool) -> None:
        if show:
            self.notebook.pack_forget()
            self.error_pane.pack(fill="both", expand=True)
        else:
            self.error_pane.pack_forget()
            self.notebook.pack(fill="both", expand=True)
        self.error_view_shown = show
        self.error_view_var.set(show)
        self.error_button.configure(text="Show normal view" if show else "Show error")

    def show_error_view(self) -> None:
        if self.current_error is not None:
            self._set_error_view(True)

    def show_normal_view(self) -> None:
        self._set_error_view(False)

    def toggle_error_view(self):
        if self.error_view_shown:
            self.show_normal_view()
        elif self.current_error is not None:
            self.show_error_view()
        else:
            self.error_view_var.set(False)
            self.status_var.set("no transformation error to show")
        return "break"

    # ------------------------------------------------------------------ step-2 failure marks
    TP_ERROR_BG = "#ffb3b3"

    def _pending_ast_failure(self):
        """The remembered step-2 failure if it belongs to the current editor text, else None."""
        if self._ast_failure is not None and self._ast_failure[0] == self.source():
            return self._ast_failure
        return None

    @staticmethod
    def _mark_lines(widget: tk.Text, lines, tag: str = ERROR_TAG) -> None:
        for ln in lines:
            widget.tag_add(tag, "%d.0" % ln, "%d.0 lineend+1c" % ln)

    def _show_to_python_code(self, res, mark_lines=()) -> None:
        self._set_text(self.tp_text, res.new_text)
        self._set_text(self.tp_gutter, "\n".join("%4d <- %s" % (n, "" if o is None else o)
                                                 for n, o in res.mapping_rows()))
        self.tp_text.tag_remove(ERROR_TAG, "1.0", "end")
        self.tp_text.tag_remove(TP_AST_ERROR_TAG, "1.0", "end")
        self._mark_lines(self.tp_text, mark_lines, TP_AST_ERROR_TAG)
        if mark_lines:
            self.tp_text.see("%d.0" % mark_lines[0])

    def _remember_ast_failure(self, err: ErrorData) -> None:
        """Step 2 failed after step 1 succeeded: keep the converted code and mark the error lines."""
        tp = err.to_python
        if err.step != "AST" or tp is None:
            self._forget_ast_failure()
            return
        self._ast_failure = (self.source(), err, tp)
        self._show_to_python_code(tp, err.tp_lines)
        self.tp_info.configure(text="step 2 (AST) failed" + (
            " - marked: to-python line(s) %s" % ", ".join(map(str, err.tp_lines)) if err.tp_lines else ""))
        if err.source_lines:
            self.text.tag_remove(ERROR_TAG, "1.0", "end")
            self._mark_lines(self.text, err.source_lines)

    def _report_error(self, err: ErrorData) -> str:
        """Show a transformation error in the error pane (and highlight its line in the editor)."""
        self.current_error = err
        self._set_text(self.error_text, err.text)
        if err.is_startup_error:
            self.error_title.configure(text="Startup config error (%s)" % err.stage)
        else:
            self.error_title.configure(text="Transformation error in step %s (%s)" % (err.step, err.stage))
        self.error_button.configure(state="normal")
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        if err.lineno:
            self.text.tag_add(ERROR_TAG, "%d.0" % err.lineno, "%d.0 lineend+1c" % err.lineno)
            self.text.see("%d.0" % err.lineno)
        msg = "%s: %s" % (err.exc_type, err.message)
        if err.lineno:
            msg += " (line %d)" % err.lineno
        if err.is_startup_error:
            self.status_var.set("startup config failed - %s" % msg)
        else:
            self.status_var.set("step %s failed - %s" % ("1 (to python)" if err.step == "to python" else "2 (AST)", msg))
        if self.auto_hide_var.get():
            self._set_error_view(True)
        else:
            # keep the normal panes; the error is one click (or F8) away
            self.error_button.configure(text="Show error")
        return msg

    def _clear_error(self) -> None:
        """A successful transformation clears the error and returns to the normal view."""
        self.current_error = None
        self._set_text(self.error_text, "")
        self.error_title.configure(text="Transformation error")
        self.error_button.configure(state="disabled", text="Show error")
        if self.error_view_shown:
            self._set_error_view(False)
        self.text.tag_remove(ERROR_TAG, "1.0", "end")

    def _build_syspath_tab(self):
        tab = ttk.Frame(self.notebook, padding=4)
        self.syspath_tab = tab
        self.notebook.add(tab, text="sys.path")
        self.syspath_info = ttk.Label(tab, text="Extra sys.path folders (used by steps 1-3). Folders marked "
                                                + LOCKED_PREFIX.strip() + " come from the file's startup config "
                                                "(<name>_syntax_prepare.json) and are always first, before the file's "
                                                "own folder; they cannot be removed or moved. The other folders come "
                                                "after them and can only be chosen with the folder dialog.")
        auto_wrap(self.syspath_info).pack(fill="x")
        self.path_list = tk.Listbox(tab, height=6, exportselection=False)
        self.path_list.pack(fill="both", expand=True)
        self.path_list.bind("<<ListboxSelect>>", self._update_path_buttons)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Button(row, text="Add folder...", command=self.add_sys_path).pack(side="left")
        self.path_remove_button = ttk.Button(row, text="Remove", command=self.remove_sys_path)
        self.path_remove_button.pack(side="left", padx=4)
        self.path_up_button = ttk.Button(row, text="Up", command=lambda: self.move_sys_path(-1))
        self.path_up_button.pack(side="left")
        self.path_down_button = ttk.Button(row, text="Down", command=lambda: self.move_sys_path(1))
        self.path_down_button.pack(side="left", padx=4)

    def _build_argv_tab(self):
        tab = ttk.Frame(self.notebook, padding=4)
        self.argv_tab = tab
        self.notebook.add(tab, text="sys.argv")
        self.argv_info = ttk.Label(tab, text="Arguments of the program: sys.argv[1:] of step 3, in this order. \"Add sys.argv...\" "
                                             "asks for a command line, splits it like a shell and appends the words after the "
                                             "existing entries.")
        auto_wrap(self.argv_info).pack(fill="x")
        self.argv_list = tk.Listbox(tab, height=6, selectmode="extended", exportselection=False)
        self.argv_list.pack(fill="both", expand=True)
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Button(row, text="Add sys.argv...", command=self.add_sys_argv).pack(side="left")
        ttk.Button(row, text="Remove", command=self.remove_sys_argv).pack(side="left", padx=4)
        ttk.Button(row, text="Up", command=lambda: self.move_sys_argv(-1)).pack(side="left")
        ttk.Button(row, text="Down", command=lambda: self.move_sys_argv(1)).pack(side="left", padx=4)
        ttk.Button(row, text="Clear sys.argv", command=self.clear_sys_argv).pack(side="left", padx=(12, 0))

    def _bind_keys(self):
        r = self.root
        r.bind("<Control-n>", lambda e: self.new_file())
        r.bind("<Control-o>", lambda e: (self.open_file(), "break")[1])
        r.bind("<Control-s>", lambda e: self.save())
        r.bind("<Control-S>", lambda e: self.save_as())
        if self.aqua:
            # macOS: the same shortcuts with the Command key (Cmd+H hides the app: Replace is
            # Option+Command+F, as in IDLE; Cmd+G / Cmd+Shift+G find next / previous)
            r.bind("<Command-n>", lambda e: self.new_file())
            r.bind("<Command-o>", lambda e: (self.open_file(), "break")[1])
            r.bind("<Command-s>", lambda e: self.save())
            r.bind("<Command-S>", lambda e: self.save_as())
            for seq, handler in self._mac_search_keys():
                r.bind(seq, handler)
        r.bind("<F5>", lambda e: self.step_run())
        r.bind("<F6>", lambda e: self.step_to_python())
        r.bind("<F7>", lambda e: self.step_ast())
        r.bind("<F8>", lambda e: self.toggle_error_view())
        r.bind("<F9>", lambda e: (self.clear_cache(), "break")[1])
        r.bind("<Control-f>", self._on_ctrl_f)
        r.bind("<Control-F>", self._on_ctrl_f)
        r.bind("<Control-h>", self._on_ctrl_h)
        r.bind("<Control-H>", self._on_ctrl_h)
        r.bind("<F3>", self._on_f3)
        r.bind("<Shift-F3>", self._on_shift_f3)
        self.text.bind("<Tab>", self._tab)
        self.text.bind("<Return>", self._newline)
        self.text.bind("<<Modified>>", self._on_modified)
        self.text.bind("<KeyRelease>", self._on_key)
        self.text.bind("<ButtonRelease>", self._on_key)
        # the cursor can also move without a key / button release: selection by dragging, menu commands,
        # undo, replace, search ... (Tk 8.5+ virtual event)
        self.text.bind("<<Selection>>", self._on_cursor_moved, add="+")
        self.text.bind("<FocusIn>", self._on_cursor_moved, add="+")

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

    def _on_cursor_moved(self, event=None):
        try:
            self._update_cursor_position()
        except tk.TclError:
            pass

    def _on_key(self, event=None):
        self._update_cursor_position()
        if self._recolor_after is not None:
            self.root.after_cancel(self._recolor_after)
        self._recolor_after = self.root.after(500, self.update_coloring)

    def _on_modified(self, event=None):
        self._update_title()
        if self.text.edit_modified() and self._ast_failure is not None and self._ast_failure[0] != self.source():
            self._forget_ast_failure()

    def _forget_ast_failure(self) -> None:
        """Drop the remembered step-2 failure and the lines it marked."""
        err = self._ast_failure[1] if self._ast_failure is not None else None
        self._ast_failure = None
        self.tp_text.tag_remove(TP_AST_ERROR_TAG, "1.0", "end")
        if err is not None and err.source_lines:
            for ln in err.source_lines:
                self.text.tag_remove(ERROR_TAG, "%d.0" % ln, "%d.0 lineend+1c" % ln)

    def source(self) -> str:
        return self.text.get("1.0", "end-1c")

    def filename(self) -> str:
        return self.path or model.UNTITLED

    def set_source(self, text: str) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.edit_reset()
        self.text.edit_modified(False)
        self._forget_ast_failure()
        self.text.tag_remove(ERROR_TAG, "1.0", "end")
        self._on_cursor_moved()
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
        self._sync_prepare()
        src = self.source()
        try:
            directive, _ = model.parse_directive(src, self.filename())
            name = directive.module_name if directive else None
        except Exception:  # noqa: BLE001
            name = None
        key = (name, tuple(self.sys_path.all_entries))
        if key == self._color_key and self._color_generation == self.worker.generation and not force:
            return
        self._color_key = key
        if name is None:
            spec, err = model.ColorizeSpec(), None       # plain Python: no worker needed
        else:
            # the worker imports the module and calls colorize_pattern; we get the patterns as data
            base_groups = list(model._base_prog()[0].groupindex)
            _, spec, err = self.worker.coloring(src, self.filename(), self.sys_path.entries, base_groups)
        self._color_generation = self.worker.generation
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
        self._sync_prepare()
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
    def _show_paths(self) -> None:
        """Redraw the sys.path list: the locked startup-config folders first, then the user's."""
        sel = self.path_list.curselection()
        self.path_list.delete(0, "end")
        for p in self.sys_path.locked:
            self.path_list.insert("end", LOCKED_PREFIX + p)
            self.path_list.itemconfigure("end", foreground=LOCKED_FG, selectforeground=LOCKED_FG)
        for p in self.sys_path:
            self.path_list.insert("end", p)
        for i in sel:
            if i < self.path_list.size():
                self.path_list.selection_set(i)
        self._update_path_buttons()

    def _update_path_buttons(self, event=None) -> None:
        """Remove / Up / Down are disabled for the locked entries, and Up for the first user entry
        (nothing may move above the locked ones)."""
        sel = self.path_list.curselection()
        n = len(self.sys_path.locked)
        total = n + len(self.sys_path)
        locked = any(i < n for i in sel)
        up = not sel or (not locked and sel[0] > n)
        down = not sel or (not locked and sel[0] < total - 1)
        for button, ok in ((self.path_remove_button, not locked), (self.path_up_button, up),
                           (self.path_down_button, down)):
            button.state(["!disabled"] if ok else ["disabled"])

    def _sync_prepare(self):
        """Read the edited file's startup config (cached until the JSON file changes or Clear cache)
        and show its folders as the locked entries of the sys.path list."""
        state = self.worker.prepare_state(self.filename())
        if list(state.paths) != self.sys_path.locked:
            dropped = self.sys_path.set_locked(state.paths)
            self._show_paths()
            if dropped:
                self.status_var.set("now in the startup config, removed from the list: %s" % ", ".join(dropped))
        return state

    def _user_index(self, index: int) -> Optional[int]:
        """The index into the user's entries of a list index, or None for a locked entry."""
        n = len(self.sys_path.locked)
        return index - n if index >= n else None

    def _refresh_paths(self):
        self._show_paths()
        if self.worker.worker is not None:
            self.worker.restart("sys.path folders changed", self.filename(), self.sys_path.entries)
        self.update_coloring(force=True)

    def add_sys_path(self):
        """The only way to add an entry: pick a folder in the file explorer dialog."""
        folder = filedialog.askdirectory(parent=self.root, mustexist=True, title="Add a folder to sys.path")
        if folder:
            self.add_sys_path_folder(folder)

    def add_sys_path_folder(self, folder: str) -> None:
        if self.sys_path.is_locked(folder):
            self.status_var.set("already on the list (from the startup config): %s" % folder)
        elif not self.sys_path.add(folder):
            self.status_var.set("already on the list: %s" % folder)
        else:
            self._refresh_paths()
        self.notebook.select(self.syspath_tab)

    def remove_sys_path(self):
        sel = self.path_list.curselection()
        if any(self._user_index(i) is None for i in sel):
            self.status_var.set("folders from the startup config cannot be removed")
        for i in reversed(sel):
            u = self._user_index(i)
            if u is not None:
                self.sys_path.remove_at(u)
        self._refresh_paths()

    def move_sys_path(self, delta: int):
        sel = self.path_list.curselection()
        if not sel:
            return
        u = self._user_index(sel[0])
        if u is None:
            self.status_var.set("folders from the startup config cannot be moved")
            return
        new = self.sys_path.move(u, delta) + len(self.sys_path.locked)
        self._refresh_paths()
        self.path_list.selection_clear(0, "end")
        self.path_list.selection_set(new)
        self._update_path_buttons()

    # ------------------------------------------------------------------ sys.argv
    @staticmethod
    def _argv_display(arg: str) -> str:
        """An argument as shown in the list: as is, or quoted when that would be ambiguous."""
        return arg if arg and arg == arg.strip() and arg.isprintable() else repr(arg)

    def _update_argv_summary(self) -> None:
        text = repr(self.argv.entries)
        self.argv_summary_var.set(text if len(text) <= 120 else text[:119] + "\u2026")

    def _refresh_argv(self) -> None:
        self.argv_list.delete(0, "end")
        for a in self.argv:
            self.argv_list.insert("end", self._argv_display(a))
        self._update_argv_summary()

    def ask_command_line(self) -> Optional[str]:
        """Prompt for a command line (modal). Returns the text, or None if cancelled."""
        dlg = CommandLineDialog(
            self.root, "Add sys.argv",
            "Command-line arguments to append to sys.argv[1:]. They are split like a shell does: spaces "
            "separate words, quotes group words (\"a b\" or 'a b'), a backslash escapes the next character "
            "(on Windows backslashes are literal, so C:\\dir\\file works).", model.split_args)
        self.active_dialog = dlg
        try:
            return dlg.show()
        finally:
            self.active_dialog = None

    def add_sys_argv(self) -> Optional[List[str]]:
        """Ask for a command line and APPEND its words to sys.argv[1:] (existing entries stay and keep
        their order; adding again appends again). Returns the added words (None if cancelled)."""
        text = self.ask_command_line()
        if text is None:
            return None
        return self.add_argv_text(text)

    def add_argv_text(self, text: str) -> Optional[List[str]]:
        try:
            words = self.argv.add_command_line(text)
        except ValueError as exc:
            self.status_var.set("cannot parse the arguments: %s" % exc)
            return None
        if not words:
            self.status_var.set("no arguments entered")
            return words
        self._refresh_argv()
        self.status_var.set("sys.argv[1:] now has %d argument(s) (added %d)" % (len(self.argv), len(words)))
        self.notebook.select(self.argv_tab)
        return words

    def remove_sys_argv(self):
        for i in reversed(self.argv_list.curselection()):
            self.argv.remove_at(i)
        self._refresh_argv()

    def move_sys_argv(self, delta: int):
        sel = self.argv_list.curselection()
        if sel:
            new = self.argv.move(sel[0], delta)
            self._refresh_argv()
            self.argv_list.selection_set(new)

    def clear_sys_argv(self) -> None:
        """Remove ALL sys.argv[1:] entries."""
        self.argv.clear()
        self._refresh_argv()
        self.status_var.set("sys.argv[1:] cleared")

    def clear_cache(self) -> Optional[int]:
        """Clear cache (toolbar button, Run menu, F9): stop the worker process and start a new one,
        so every syntax module is imported from disk again and the worker's step-1 cache is empty.
        The To Python / AST views and the error pane are cleared, and the coloring is refreshed.
        Returns the new worker's process id."""
        self.worker.clear(self.filename(), self.sys_path.entries)
        self._sync_prepare()
        for t in (self.tp_text, self.tp_gutter, *self.ast_texts):
            self._set_text(t, "")
        self.tp_info.configure(text="cache cleared - run step 1 again")
        self.ast_info.configure(text="cache cleared - run step 2 again")
        self.hunks, self._hunk_index = [], -1
        self._forget_ast_failure()
        self.tp_text.tag_remove(ERROR_TAG, "1.0", "end")
        self._clear_error()
        self.update_coloring(force=True)
        self.status_var.set("cache cleared: new worker process (pid %s)" % self.worker.pid)
        return self.worker.pid

    def _after_worker_request(self) -> None:
        """A step may have replaced the worker (changed code, crash): recolor with the new one."""
        if self._color_generation != self.worker.generation:
            self.update_coloring(force=True)

    # ------------------------------------------------------------------ steps
    @staticmethod
    def _set_text(widget: tk.Text, content: str) -> None:
        widget.delete("1.0", "end")
        widget.insert("1.0", content)

    def step_to_python(self):
        """Step 1: show the Python code produced by the syntax module's text_editor."""
        self.notebook.select(0)
        self._sync_prepare()
        res, err = self.worker.step_to_python(self.source(), self.filename(), self.sys_path.entries)
        self._after_worker_request()
        pending = self._pending_ast_failure()
        if err is not None:
            self._forget_ast_failure()
            msg = self._report_error(err)
            self.tp_info.configure(text=msg)
            if res is None:
                self._set_text(self.tp_text, "")
                self._set_text(self.tp_gutter, "")
                return None
            # ast.parse of the produced code failed: still show the produced code below
        elif pending is not None:
            # step 2 failed earlier for this text: keep showing that error and its marks
            err2 = pending[1]
            self._show_to_python_code(res, err2.tp_lines)
            self.text.tag_remove(ERROR_TAG, "1.0", "end")
            self._mark_lines(self.text, err2.source_lines)
            self.show_normal_view()
            self.notebook.select(0)
            self.tp_info.configure(text="step 2 (AST) failed" + (
                " - marked: to-python line(s) %s" % ", ".join(map(str, err2.tp_lines)) if err2.tp_lines else ""))
            return res
        else:
            self._forget_ast_failure()
            self._clear_error()
        self._set_text(self.tp_text, res.new_text)
        self._set_text(self.tp_gutter, "\n".join("%4d <- %s" % (n, "" if o is None else o)
                                                 for n, o in res.mapping_rows()))
        info = ("no syntax import: plain Python" if not res.has_directive else
                "text_editor of %s; left column: to-python line <- original line" % res.module_name)
        self.tp_text.tag_remove(ERROR_TAG, "1.0", "end")
        if res.parse_error_msg is not None:
            lineno = res.parse_error_lineno
            info += " | ast.parse failed: %s (to-python line %s)" % (res.parse_error_msg, lineno)
            if lineno:
                self.tp_text.tag_add(ERROR_TAG, "%d.0" % lineno, "%d.0 lineend+1c" % lineno)
                self.tp_text.see("%d.0" % lineno)
        else:
            self.status_var.set("to python: %d lines" % len(res.new_text.splitlines()))
        self.tp_info.configure(text=info)
        return res

    def step_ast(self):
        """Step 2: ast.parse(to-python code) next to the tree after ast_editor."""
        self.notebook.select(1)
        self._sync_prepare()
        cmp, err = self.worker.step_ast(self.source(), self.filename(), self.sys_path.entries,
                                        include_attributes=self.include_attributes.get())
        self._after_worker_request()
        if err is not None:
            msg = self._report_error(err)
            self.ast_info.configure(text=msg)
            for t in self.ast_texts:
                self._set_text(t, "")
            self._remember_ast_failure(err)
            return None
        self._forget_ast_failure()
        self._clear_error()
        for t, dump, marks in ((self.ast_texts[0], cmp.before_dump, cmp.marks_before),
                               (self.ast_texts[1], cmp.after_dump, cmp.marks_after)):
            self._set_text(t, dump)
            for line, kind in marks.items():
                t.tag_add(kind, "%d.0" % line, "%d.0 lineend+1c" % line)
        self.hunks, self._hunk_index = cmp.hunks, -1
        if cmp.module_name is None:
            text = "no syntax import: nothing to compare"
        elif cmp.changed:
            text = "ast_editor of %s changed the tree (%d difference(s))" % (cmp.module_name, len(cmp.hunks))
        else:
            text = "ast_editor of %s left the tree unchanged" % cmp.module_name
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
    def output_text_content(self) -> str:
        """Everything shown in the Output pane: the run header, stdout and stderr in the order it
        arrived, echoed stdin lines and the exit status line."""
        return self.out_text.get("1.0", "end-1c")

    def copy_all_output(self) -> str:
        """Put the whole output on the clipboard. Returns the copied text."""
        text = self.output_text_content()
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set("copied all output (%d characters)" % len(text))
        return text

    def _copy_output(self, event=None):
        """Ctrl+C / Ctrl+Insert / menu Copy in the Output pane: the selection, or the whole output
        when nothing is selected."""
        try:
            selected = self.out_text.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
            self.status_var.set("copied %d characters" % len(selected))
        else:
            self.copy_all_output()
        return "break"

    def _append_output(self, data: str, stream: str) -> None:
        """Append plain text (ANSI escapes removed) to the Output pane."""
        if stream != "info":
            data = self.strip_ansi[stream].feed(data)
        self.out_text.insert("end", data, (stream,))
        self.out_text.see("end")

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
        argv = self.argv.entries
        cmd, env, cwd = model.build_run_command(self.path, argv, self.sys_path)
        self.notebook.select(self.output_tab)
        self.strip_ansi = {"stdout": model.AnsiStripper(), "stderr": model.AnsiStripper()}
        self.out_text.focus_set()   # so that Ctrl+C / Ctrl+A act on the output, not on the editor
        self._closed_streams = 0
        self.show_normal_view()   # the run output lives in the normal view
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
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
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

    # ------------------------------------------------------------------ search / replace
    # Ctrl+F opens the Find / Replace window, F3 / Shift+F3 find the next / previous match and Ctrl+H opens
    # the window for replacing. The pane that is searched is the one that was clicked (or focused) last:
    # the user source (find and replace), the To Python pane or one of the two AST panes (find only).
    # The Output, Error and line-map panes are not searchable. Matches are highlighted with tags, so
    # the read-only panes are never made editable.
    def _setup_search(self) -> None:
        panes = [(self.text, "user source", True),
                 (self.tp_text, "To Python", True),
                 (self.ast_texts[0], "AST (ast.parse of the converted code)", True),
                 (self.ast_texts[1], "AST (after ast_editor)", True),
                 (self.tp_gutter, "line map", False),
                 (self.out_text, "Output", False),
                 (self.error_text, "Error", False)]
        for widget, name, supported in panes:
            self._search_panes[widget] = (name, supported)
            widget.bind("<Button-1>", lambda e, w=widget: self._remember_search_pane(w), add="+")
            widget.bind("<FocusIn>", lambda e, w=widget: self._remember_search_pane(w), add="+")
            # bound on the widget itself: Tk's own Ctrl+F / Ctrl+H (move right / backspace) must not run
            for seq, handler in (("<Control-f>", self._on_ctrl_f), ("<Control-F>", self._on_ctrl_f),
                                 ("<Control-h>", self._on_ctrl_h), ("<Control-H>", self._on_ctrl_h),
                                 ("<F3>", self._on_f3), ("<Shift-F3>", self._on_shift_f3)):
                widget.bind(seq, handler)
            if self.aqua:
                for seq, handler in self._mac_search_keys():
                    widget.bind(seq, handler)
            if supported:
                for tag, color in FIND_COLORS.items():
                    widget.tag_configure(tag, background=color)
                    widget.tag_raise(tag)
                widget.tag_raise("sel")
        self._search_widget = self.text

    def _mac_search_keys(self):
        """(sequence, handler) pairs of the macOS search shortcuts."""
        return (("<Command-f>", self._on_ctrl_f), ("<Command-F>", self._on_ctrl_f),
                ("<Option-Command-f>", self._on_ctrl_h), ("<Option-Command-F>", self._on_ctrl_h),
                ("<Command-g>", self._on_f3), ("<Command-G>", self._on_shift_f3))

    def _remember_search_pane(self, widget) -> None:
        if widget in self._search_panes and widget is not self._search_widget:
            self._search_widget = widget
            self._refresh_find_dialog_target()
            if self.find_dialog is not None:
                self.refresh_highlights()

    def search_target(self) -> tuple:
        """(widget, name, supported) of the pane that the next search looks at."""
        widget = self._search_widget or self.text
        name, supported = self._search_panes[widget]
        return widget, name, supported

    def _on_ctrl_f(self, event):
        self._remember_search_pane(event.widget)
        self.open_find()
        return "break"

    def _on_ctrl_h(self, event):
        self._remember_search_pane(event.widget)
        self.open_find(replace=True)
        return "break"

    def _on_f3(self, event):
        self._remember_search_pane(event.widget)
        self.find(backwards=False, open_if_empty=True)
        return "break"

    def _on_shift_f3(self, event):
        self._remember_search_pane(event.widget)
        self.find(backwards=True, open_if_empty=True)
        return "break"

    def _note_search(self, message: str, error: bool = False) -> None:
        self.search_message, self.search_error = message, error
        self.status_var.set(message)
        if self.find_dialog is not None:
            self.find_dialog.show_message(message, error)

    def _refresh_find_dialog_target(self) -> None:
        if self.find_dialog is not None:
            widget, name, supported = self.search_target()
            self.find_dialog.update_target(name, supported, widget is self.text)

    def _pull_dialog(self) -> None:
        """Take the query, replacement and options from the Find window if it is open."""
        if self.find_dialog is not None:
            self.search_query, self.search_replacement, self.search_options = self.find_dialog.settings()

    def set_search(self, query=None, replacement=None, mode=None, match_case=None, whole_word=None,
                   wrap=None) -> None:
        """Set the search parameters (also in the Find window when it is open)."""
        self._pull_dialog()
        if query is not None:
            self.search_query = query
        if replacement is not None:
            self.search_replacement = replacement
        o = self.search_options
        self.search_options = search.SearchOptions(
            mode=o.mode if mode is None else mode,
            match_case=o.match_case if match_case is None else match_case,
            whole_word=o.whole_word if whole_word is None else whole_word,
            wrap=o.wrap if wrap is None else wrap)
        d = self.find_dialog
        if d is not None:
            d.find_var.set(self.search_query)
            d.replace_var.set(self.search_replacement)
            d.mode_var.set(search.MODE_LABELS[self.search_options.mode])
            d.case_var.set(self.search_options.match_case)
            d.word_var.set(self.search_options.whole_word)
            d.wrap_var.set(self.search_options.wrap)

    def search_changed(self) -> None:
        """The query or an option was edited in the Find window: re-highlight (without moving)."""
        self._pull_dialog()
        self.refresh_highlights()

    @staticmethod
    def _selected_text(widget: tk.Text) -> str:
        try:
            return widget.get("sel.first", "sel.last")
        except tk.TclError:
            return ""

    def open_find(self, replace: bool = False) -> bool:
        """Show the Find / Replace window for the pane that was clicked last. Returns False (and says why
        in the status bar) for a pane that cannot be searched."""
        widget, name, supported = self.search_target()
        if not supported:
            self._note_search("Search is not supported in the %s pane (only the user source, the To Python "
                              "pane and the AST panes can be searched)" % name, error=True)
            self._refresh_find_dialog_target()
            return False
        self._pull_dialog()
        picked = self._selected_text(widget)
        if picked and "\n" not in picked and len(picked) <= 200 and self.search_options.mode == "text":
            self.search_query = picked
        if self.find_dialog is None:
            self.find_dialog = FindDialog(self, self.search_query, self.search_replacement, self.search_options)
        else:
            self.set_search(query=self.search_query)
        self._refresh_find_dialog_target()
        if replace and widget is not self.text:
            self._note_search("Replace works only in the user source editor, not in the %s pane" % name,
                              error=True)
        self.find_dialog.present(replace)
        self.refresh_highlights()
        return True

    def close_find_dialog(self) -> None:
        dialog, self.find_dialog = self.find_dialog, None
        self._clear_find_tags()
        if dialog is not None:
            dialog.destroy()

    def _close_dialogs(self) -> None:
        if self.active_dialog is not None:
            try:
                self.active_dialog.top.destroy()
            except tk.TclError:
                pass
        self.close_find_dialog()

    def _clear_find_tags(self) -> None:
        for widget, (_, supported) in self._search_panes.items():
            if supported:
                for tag in (FIND_TAG, FIND_CUR_TAG):
                    widget.tag_remove(tag, "1.0", "end")

    def _compile_query(self) -> Optional["re.Pattern"]:
        self._pull_dialog()
        try:
            return search.compile_query(self.search_query, self.search_options)
        except search.SearchError as exc:
            self._note_search(str(exc), error=True)
            return None

    def _tag_all(self, widget, text, index, pattern) -> list:
        """Highlight every match (up to search.MAX_HIGHLIGHTS) and return the list of all matches."""
        for tag in (FIND_TAG, FIND_CUR_TAG):
            widget.tag_remove(tag, "1.0", "end")
        matches = search.find_all(pattern, text, search.MAX_HIGHLIGHTS + 1)
        for start, end in matches[:search.MAX_HIGHLIGHTS]:
            if end > start:
                widget.tag_add(FIND_TAG, index.to_index(start), index.to_index(end))
        return matches

    def refresh_highlights(self) -> int:
        """Highlight all matches of the current query in the searched pane (nothing else changes).
        Returns the number of matches (0 for an empty / invalid query or an unsearchable pane)."""
        self._clear_find_tags()
        widget, name, supported = self.search_target()
        if not supported:
            return 0
        self._pull_dialog()
        if not self.search_query:
            if self.find_dialog is not None:
                self.find_dialog.show_message("")
            return 0
        pattern = self._compile_query()
        if pattern is None:
            return 0
        text = widget.get("1.0", "end-1c")
        matches = self._tag_all(widget, text, search.LineIndex(text), pattern)
        n = len(matches)
        self._note_search("%s%d match(es) in %s" % ("more than " if n > search.MAX_HIGHLIGHTS else "",
                                                     min(n, search.MAX_HIGHLIGHTS), name))
        return n

    def _reveal(self, widget) -> None:
        """Make the tab / view that contains a searched pane visible."""
        if widget is self.text or widget.winfo_viewable():
            return
        if self.error_view_shown:
            self.show_normal_view()
        self.notebook.select(self.tp_tab if widget is self.tp_text else self.ast_tab)

    def find(self, backwards: bool = False, open_if_empty: bool = False, _prefix: str = "") -> bool:
        """Find the next (or previous) match in the searched pane, select and show it, and highlight all
        matches. Returns whether a match was found. Errors (empty or invalid query, unsupported pane)
        are reported in the status bar / Find window, never raised."""
        widget, name, supported = self.search_target()
        if not supported:
            self._note_search("Search is not supported in the %s pane (only the user source, the To Python "
                              "pane and the AST panes can be searched)" % name, error=True)
            return False
        self._pull_dialog()
        if open_if_empty and not self.search_query:
            self.open_find()
            return False
        pattern = self._compile_query()
        if pattern is None:
            self._clear_find_tags()
            return False
        text = widget.get("1.0", "end-1c")
        index = search.LineIndex(text)
        matches = self._tag_all(widget, text, index, pattern)
        sel = widget.tag_ranges("sel")
        if sel:
            pos = index.to_offset(str(sel[0] if backwards else sel[1]))
        else:
            pos = index.to_offset(widget.index("insert"))
        found = search.find_next(pattern, text, pos, backwards, self.search_options.wrap)
        if found is None:
            self._note_search("%s%r not found in %s" % (_prefix, self.search_query, name), error=True)
            return False
        start, end, wrapped = found
        self._reveal(widget)
        a, b = index.to_index(start), index.to_index(end)
        widget.tag_remove("sel", "1.0", "end")
        widget.tag_add("sel", a, b)
        widget.mark_set("insert", a if backwards else b)
        if end > start:
            widget.tag_add(FIND_CUR_TAG, a, b)
        widget.see(a)
        n = len(matches)
        number = matches.index((start, end)) + 1 if (start, end) in matches else 0
        self._note_search("%sMatch %d of %s%d in %s%s" % (
            _prefix, number, "more than " if n > search.MAX_HIGHLIGHTS else "", min(n, search.MAX_HIGHLIGHTS),
            name, " (wrapped around)" if wrapped else ""))
        return True

    def _edit_source(self, edits) -> None:
        """Apply (start, end, new text) edits, given as offsets into source(), to the editor as ONE undo
        step. The edits go through the Percolator like typing, so the coloring follows."""
        t = self.text
        index = search.LineIndex(self.source())
        auto = t.cget("autoseparators")
        t.configure(autoseparators=False)
        t.edit_separator()
        try:
            for start, end, new in reversed(edits):      # from the end, so earlier offsets stay valid
                a = index.to_index(start)
                if end > start:
                    t.delete(a, index.to_index(end))
                if new:
                    t.insert(a, new)
        finally:
            t.edit_separator()
            t.configure(autoseparators=auto)
        self._after_source_edit()

    def _after_source_edit(self) -> None:
        """What typing triggers: drop a stale step-2 failure, refresh the title, schedule recoloring."""
        if self._ast_failure is not None and self._ast_failure[0] != self.source():
            self._forget_ast_failure()
        self._update_title()
        if self._recolor_after is not None:
            self.root.after_cancel(self._recolor_after)
        self._recolor_after = self.root.after(500, self.update_coloring)

    def _editor_for_replace(self) -> bool:
        widget, name, supported = self.search_target()
        if widget is not self.text:
            self._note_search("Replace works only in the user source editor, not in the %s pane" % name,
                              error=True)
            return False
        return True

    def replace_current(self) -> bool:
        """Replace the selected match in the editor (if the selection is a match) and go on to the next
        match. If the selection is not a match, just find the next one. Editor only."""
        if not self._editor_for_replace():
            return False
        pattern = self._compile_query()
        if pattern is None:
            return False
        text = self.source()
        index = search.LineIndex(text)
        sel = self.text.tag_ranges("sel")
        if sel:
            start, end = index.to_offset(str(sel[0])), index.to_offset(str(sel[1]))
            m = pattern.search(text, start)
            if m is not None and m.start() == start and m.end() == end:
                try:
                    new = search.expand_replacement(m, self.search_replacement, self.search_options.mode)
                except search.SearchError as exc:
                    self._note_search(str(exc), error=True)
                    return False
                self._edit_source([(start, end, new)])
                self.text.tag_remove("sel", "1.0", "end")
                self.text.mark_set("insert", search.LineIndex(self.source()).to_index(start + len(new)))
                self.find(_prefix="Replaced 1 occurrence. ")
                return True
        self.find()
        return False

    def replace_all_matches(self) -> int:
        """Replace every match in the editor (one undo step). Returns the number of replacements."""
        if not self._editor_for_replace():
            return 0
        pattern = self._compile_query()
        if pattern is None:
            return 0
        try:
            edits = search.replace_all(pattern, self.source(), self.search_replacement, self.search_options.mode)
        except search.SearchError as exc:
            self._note_search(str(exc), error=True)
            return 0
        if not edits:
            self._note_search("%r not found in user source" % self.search_query, error=True)
            return 0
        self._edit_source(edits)
        self.text.tag_remove("sel", "1.0", "end")
        n = self.refresh_highlights()
        self._note_search("Replaced %d occurrence(s) (Ctrl+Z undoes all of them)%s" % (
            len(edits), "" if not n else "; %d match(es) remain" % n))
        return len(edits)

    # ------------------------------------------------------------------ closing
    def close(self):
        if not self.maybe_save():
            return
        self.destroy()

    def destroy(self):
        """Stop the program (if any) and the worker process, cancel timers and destroy the window
        without asking."""
        self._close_dialogs()
        self.worker.close()
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        for after in (self._poll_after, self._recolor_after):
            if after is not None:
                try:
                    self.root.after_cancel(after)
                except tk.TclError:
                    pass
        self._poll_after = self._recolor_after = None
        # idlelib's ColorDelegator keeps its own pending "after" callback (recolorize); removing the
        # filter does not cancel it, so it would fire after the widget is gone and Tcl would print
        # 'invalid command name "...recolorize"'. close() cancels it and stops the colorizer.
        for colorizer, percolator in ((self.colorizer, self.percolator), (self.tp_colorizer, self.tp_percolator)):
            try:
                colorizer.close()
                percolator.close()
            except (tk.TclError, AttributeError):
                pass
        self._cancel_all_after()
        self.root.destroy()

    def _cancel_all_after(self) -> None:
        """Cancel every pending "after" callback of the interpreter (timers and idle callbacks of
        the window's own and of idlelib's helpers), so none runs after the window is destroyed."""
        try:
            pending = self.root.tk.splitlist(self.root.tk.call("after", "info"))
        except tk.TclError:
            return
        for after in pending:
            try:
                self.root.after_cancel(after)
            except tk.TclError:
                pass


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
