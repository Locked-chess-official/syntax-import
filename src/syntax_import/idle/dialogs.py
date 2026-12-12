"""Dialog windows of the editor: the non-modal Find / Replace window and the command-line prompt
used by "Add sys.argv...". They only collect input; all the work is done by :class:`IdleApp`."""

import tkinter as tk
from tkinter import ttk
from typing import Callable, List, Optional

from . import search

ERROR_FG = "#c00000"


def _place_near(top: tk.Toplevel, parent: tk.Misc) -> None:
    """Put a dialog near the top-left of its parent, but completely on the screen."""
    top.update_idletasks()
    x = parent.winfo_rootx() + 40
    y = parent.winfo_rooty() + 60
    x = max(0, min(x, top.winfo_screenwidth() - top.winfo_reqwidth() - 8))
    y = max(0, min(y, top.winfo_screenheight() - top.winfo_reqheight() - 48))
    top.geometry("+%d+%d" % (x, y))


class CommandLineDialog:
    """Modal prompt for a command line. ``parse(text)`` returns the list of arguments (or raises
    ``ValueError``); the dialog shows that list as the user types, and OK is disabled while the text
    cannot be parsed. :meth:`show` returns the text, or None if the dialog was cancelled."""

    def __init__(self, parent: tk.Misc, title: str, prompt: str, parse: Callable[[str], List[str]],
                 initial: str = ""):
        self.parent = parent
        self.parse = parse
        self.result: Optional[str] = None
        self.top = top = tk.Toplevel(parent)
        top.withdraw()
        top.title(title)
        top.transient(parent.winfo_toplevel())
        top.resizable(True, False)
        body = ttk.Frame(top, padding=10)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=prompt, justify="left", wraplength=480).pack(anchor="w")
        self.var = tk.StringVar(value=initial)
        self.entry = ttk.Entry(body, textvariable=self.var, width=60)
        self.entry.pack(fill="x", pady=(6, 4))
        self.preview = ttk.Label(body, text="", wraplength=480, justify="left")
        self.preview.pack(fill="x", anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(10, 0))
        self.cancel_button = ttk.Button(row, text="Cancel", command=self.cancel)
        self.cancel_button.pack(side="right")
        self.ok_button = ttk.Button(row, text="OK", command=self.ok, default="active")
        self.ok_button.pack(side="right", padx=(0, 6))
        self.var.trace_add("write", lambda *a: self._update_preview())
        top.bind("<Return>", lambda e: self.ok())
        top.bind("<Escape>", lambda e: self.cancel())
        top.protocol("WM_DELETE_WINDOW", self.cancel)
        self._update_preview()

    def _update_preview(self) -> None:
        text = self.var.get()
        try:
            words = self.parse(text)
        except ValueError as exc:
            self.preview.configure(text="cannot parse: %s" % exc, foreground=ERROR_FG)
            self.ok_button.state(["disabled"])
            return
        self.preview.configure(text="%d argument(s): %r" % (len(words), words), foreground="")
        self.ok_button.state(["!disabled"])

    def ok(self) -> None:
        if self.ok_button.instate(["disabled"]):
            return
        self.result = self.var.get()
        self.top.destroy()

    def cancel(self) -> None:
        self.result = None
        self.top.destroy()

    def show(self) -> Optional[str]:
        """Show the dialog and wait until it is closed."""
        top = self.top
        _place_near(top, self.parent)
        top.deiconify()
        top.grab_set()
        self.entry.focus_set()
        self.entry.selection_range(0, "end")
        top.wait_window()
        return self.result


class FindDialog:
    """The non-modal Find / Replace window. It holds the entry fields and options, and calls the
    owning :class:`IdleApp` (``app``) for every action. The app tells it which pane is searched
    (:meth:`update_target`) and shows results (:meth:`show_message`)."""

    def __init__(self, app, query: str, replacement: str, options: search.SearchOptions):
        self.app = app
        root = app.root
        self.top = top = tk.Toplevel(root)
        top.withdraw()
        top.title("Find / Replace")
        top.transient(root)
        top.resizable(True, False)
        self.find_var = tk.StringVar(value=query)
        self.replace_var = tk.StringVar(value=replacement)
        self.mode_var = tk.StringVar(value=search.MODE_LABELS[options.mode])
        self.case_var = tk.BooleanVar(value=options.match_case)
        self.word_var = tk.BooleanVar(value=options.whole_word)
        self.wrap_var = tk.BooleanVar(value=options.wrap)

        body = ttk.Frame(top, padding=8)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        self.target_label = ttk.Label(body, text="")
        self.target_label.grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(body, text="Find:").grid(row=1, column=0, sticky="w", pady=2)
        self.find_entry = ttk.Entry(body, textvariable=self.find_var, width=34)
        self.find_entry.grid(row=1, column=1, sticky="ew", padx=4)
        self.prev_button = ttk.Button(body, text="Previous", command=lambda: app.find(backwards=True))
        self.prev_button.grid(row=1, column=2, padx=2, sticky="ew")
        self.next_button = ttk.Button(body, text="Find next", command=lambda: app.find(backwards=False))
        self.next_button.grid(row=1, column=3, padx=2, sticky="ew")
        ttk.Label(body, text="Replace with:").grid(row=2, column=0, sticky="w", pady=2)
        self.replace_entry = ttk.Entry(body, textvariable=self.replace_var, width=34)
        self.replace_entry.grid(row=2, column=1, sticky="ew", padx=4)
        self.replace_button = ttk.Button(body, text="Replace", command=app.replace_current)
        self.replace_button.grid(row=2, column=2, padx=2, sticky="ew")
        self.replace_all_button = ttk.Button(body, text="Replace all", command=app.replace_all_matches)
        self.replace_all_button.grid(row=2, column=3, padx=2, sticky="ew")
        ttk.Label(body, text="Mode:").grid(row=3, column=0, sticky="w", pady=2)
        self.mode_box = ttk.Combobox(body, textvariable=self.mode_var, state="readonly", width=22,
                                     values=[search.MODE_LABELS[m] for m in search.MODES])
        self.mode_box.grid(row=3, column=1, sticky="w", padx=4)
        opts = ttk.Frame(body)
        opts.grid(row=4, column=1, columnspan=3, sticky="w", padx=4)
        for text, var in (("Match case", self.case_var), ("Whole word", self.word_var),
                          ("Wrap around", self.wrap_var)):
            ttk.Checkbutton(opts, text=text, variable=var, command=self._changed).pack(side="left", padx=(0, 10))
        self.message = ttk.Label(body, text="", wraplength=440, justify="left")
        self.message.grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.close_button = ttk.Button(body, text="Close", command=self.close)
        self.close_button.grid(row=5, column=3, sticky="e", pady=(6, 0))

        self.mode_box.bind("<<ComboboxSelected>>", lambda e: self._changed())
        self.find_entry.bind("<KeyRelease>", lambda e: self._changed())
        self.find_entry.bind("<Return>", lambda e: (app.find(backwards=False), "break")[1])
        self.find_entry.bind("<Shift-Return>", lambda e: (app.find(backwards=True), "break")[1])
        self.replace_entry.bind("<Return>", lambda e: (app.replace_current(), "break")[1])
        top.bind("<Escape>", lambda e: self.close())
        top.bind("<F3>", lambda e: (app.find(backwards=False), "break")[1])
        top.bind("<Shift-F3>", lambda e: (app.find(backwards=True), "break")[1])
        top.bind("<Control-f>", lambda e: (self.find_entry.focus_set(), "break")[1])
        top.bind("<Control-h>", lambda e: (self.replace_entry.focus_set(), "break")[1])
        if getattr(app, "aqua", False):   # macOS: Command+F; Option+Command+F is Replace (Cmd+H hides the app)
            top.bind("<Command-f>", lambda e: (self.find_entry.focus_set(), "break")[1])
            top.bind("<Option-Command-f>", lambda e: (self.replace_entry.focus_set(), "break")[1])
            top.bind("<Command-g>", lambda e: (app.find(backwards=False), "break")[1])
            top.bind("<Command-G>", lambda e: (app.find(backwards=True), "break")[1])
        top.protocol("WM_DELETE_WINDOW", self.close)

    # ---- values
    def settings(self):
        """(query, replacement, SearchOptions) as currently entered."""
        label_to_mode = {v: k for k, v in search.MODE_LABELS.items()}
        return (self.find_var.get(), self.replace_var.get(),
                search.SearchOptions(mode=label_to_mode.get(self.mode_var.get(), "text"),
                                     match_case=self.case_var.get(), whole_word=self.word_var.get(),
                                     wrap=self.wrap_var.get()))

    def _changed(self) -> None:
        self.app.search_changed()

    # ---- display
    def update_target(self, name: str, supported: bool, can_replace: bool) -> None:
        if not supported:
            self.target_label.configure(text="Search is not supported in the %s pane." % name,
                                        foreground=ERROR_FG)
        elif can_replace:
            self.target_label.configure(text="Searching in: %s (the editor: Replace works here)" % name,
                                        foreground="")
        else:
            self.target_label.configure(
                text="Searching in: %s (read-only: Replace is only available in the user source)" % name,
                foreground="")
        search_state = ["!disabled"] if supported else ["disabled"]
        for w in (self.prev_button, self.next_button, self.find_entry):
            w.state(search_state)
        replace_state = ["!disabled"] if supported and can_replace else ["disabled"]
        for w in (self.replace_button, self.replace_all_button, self.replace_entry):
            w.state(replace_state)

    def show_message(self, text: str, error: bool = False) -> None:
        self.message.configure(text=text, foreground=ERROR_FG if error else "")

    # ---- life cycle
    def present(self, replace: bool = False) -> None:
        top = self.top
        if not top.winfo_viewable():
            _place_near(top, self.app.root)
            top.deiconify()
        top.lift()
        entry = self.replace_entry if replace and str(self.replace_entry.cget("state")) != "disabled" \
            else self.find_entry
        entry.focus_set()
        self.find_entry.selection_range(0, "end")

    def close(self) -> None:
        self.app.close_find_dialog()

    def destroy(self) -> None:
        try:
            self.top.destroy()
        except tk.TclError:
            pass
