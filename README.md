# syntax-import

Run "extended Python" files: the body is ordinary Python, but the file may start with **one**
`syntax import package.module` directive naming a *syntax module* that rewrites the source text
and the AST before compilation. Tracebacks and syntax errors point at the lines of the original
file. Pure standard library, Python 3.9+.

```python
#!/usr/bin/env python3
"""Optional module docstring."""
# comments are fine
syntax import syntax_import.examples.combo
from __future__ import annotations

items = [3, 1, 2]
unless items |> len:
    print("empty list")
```

```bash
pip install syntax-import
syntax-import script.spy arg1 arg2          # or: python -m syntax_import script.spy arg1 arg2
```

## 1. Directive rules

| Rule | On violation |
| --- | --- |
| Form: `syntax import package.module` (trailing comment and backslash continuation allowed) | `DirectiveError` |
| Must be the first statement: only blank lines, comments (incl. shebang and encoding cookie) and at most one module docstring may precede it; it must not be indented | `DirectiveError` |
| Must come before every `from __future__ import` | `DirectiveError` |
| At most one per file, naming exactly one module (`syntax import a, b` is rejected) | `DirectiveError` |
| Files without a directive | run as plain Python |

`DirectiveError` is a subclass of `SyntaxError` and carries the correct file name, line number
and offending line. The text `syntax import` inside string literals is never mistaken for a directive.

**How the directive line is removed: it is blanked.** The physical line(s) of the directive are
replaced by empty lines (only the line ending is kept), so the `text` handed to the editor has the
same number of lines as the file and line numbers match one-to-one without any extra mapping.
Module docstrings and `from __future__` imports stay valid.

## 2. The syntax module contract

A syntax module is an ordinary module (pure Python or a C extension) and can be imported normally.
To be used with `syntax import` it must export:

```python
def text_editor(text: str, original_text: str, context: dict) -> tuple[str, LineMapLike]: ...
def ast_editor(tree: ast.Module, line_map: LineMap, context: dict) -> ast.Module | None: ...
```

If either is missing (or not callable), `SyntaxModuleError` (a subclass of `ImportError`) is raised.

### text_editor(text, original_text, context)

* `text`: the code to rewrite (directive line already blanked).
* `original_text`: the original code. **At top level `text == original_text` and `context` is a fresh
  `{"__all__": {"__inject__": {}}}`** (see "The context" below); when called by a composite module,
  `text` is the output of the previous step and `context["__all__"]` carries delegation information
  (see section 4).
* Returns `(new_text, line_map)`. `line_map` maps **lines of new_text -> lines of the received
  `text`** and may be:
  * `None`: identity (line structure unchanged);
  * a `dict` `{new_lineno: old_lineno or None}`; `None` / unlisted lines are synthesized lines;
  * a `list`/`tuple`: `seq[i]` is the old line of new line `i + 1`;
  * a `LineMap`.
* May raise `SyntaxError` with line numbers of the received `text`; the framework fills in the
  file name and converts the line numbers.

### ast_editor(tree, line_map, context)

* `tree`: result of `ast.parse(new_text)`; node positions refer to **new_text**.
* `line_map`: a `LineMap` mapping **tree lines -> original lines** (file lines at top level).
* `context`: the **same dict** the `text_editor` received, so information can flow between stages.
* Returns a new `ast.Module`, or `None` for in-place edits. An editor that only accepts
  `(tree, line_map)` is supported too; for callables without an inspectable signature (typical of
  C functions) three arguments are tried first, then two on an argument-count `TypeError`.
* Synthesized nodes need no positions: the framework calls `fix_missing_locations` and then remaps.

### The context and `__syntax_import_variables__`

One `context` dict is created per file and handed to `text_editor` and `ast_editor` (the same object
in both stages). Its keys are namespaced by module:

* `context["__all__"]` -- public data: what `syntax_import` itself creates (the delegation info, see
  section 4) and the `__inject__` dict below. A module keeps its private data under its own name instead.
* `context[__name__]` -- everything a syntax module stores for itself goes under **its own module
  name** (`__name__`), so that composed modules never clash.
* `context["__all__"]["__inject__"]` -- a dict that is **injected into the finally executed module as the
  variable `__syntax_import_variables__`** (the very same dict object; files without a `syntax import`
  directive get nothing injected). By convention each module first keys it by its own name:

```python
# in a syntax module
def text_editor(text, original_text, context):
    context.setdefault(__name__, {})["marker"] = "__m__"                      # private data
    context["__all__"]["__inject__"].setdefault(__name__, {})["count"] = 3    # visible at runtime
    return text, None
```

```python
# in the executed file (also available through the import hook and `exec_transformed`)
print(__syntax_import_variables__["my_syntax_module"]["count"])   # 3
```

The context is also available afterwards as `TransformResult.context`.

### LineMap

`LineMap.get(n)` is an exact lookup; `LineMap.resolve(n)` falls back to the nearest preceding
mapped line (so synthesized lines point at the line that produced them); `a.compose(b)` composes
maps (C->B with B->A gives C->A).

### Optional: static coloring pattern

A syntax module may **optionally** export a third function to contribute to *static* highlighting
(coloring) of its extended syntax, in the style of `idlelib.colorizer.make_pat`:

```python
def colorize_pattern(patterns: list, tags: dict): ...
```

* `patterns` — a list of regex *strings*. Append one alternative per coloring rule, each wrapped
  in a named group, exactly like the alternatives that `idlelib.colorizer.make_pat` joins into a
  single pattern.
* `tags` — a dict mapping a *named-group name* to a flag/tag; write one entry for every named
  group used above (the counterpart of `idlelib.colorizer.prog_group_name_to_tag`).
* The function only has to fill these two containers; its return value (if any) is ignored.

`syntax_import` itself does **not use, require or validate** this function — it is completely
optional. The editor `syntax_import.idle` (section 9) calls it on the loaded syntax modules, joins the
collected patterns into one regex and does the actual coloring; none of that logic lives in the core
package.

## 3. Pipeline and tracebacks

```
read source (honouring the encoding cookie) -> validate and blank the directive -> import syntax module
-> text_editor(text, text, context) -> ast.parse(new_text) -> ast_editor(tree, line_map, context)
-> fix_missing_locations -> remap node lines to the original file -> compile
-> exec in a fresh module (with context["__all__"]["__inject__"] injected as __syntax_import_variables__)
```

The `show` option controls what tracebacks display:

* `show="original"` (default): every AST node is remapped to original file lines, so tracebacks
  show **the code of the real file**. When a line was changed by the transformation, column offsets
  are widened to the whole line so carets never point at the wrong place. `SyntaxError`s from
  `ast.parse`, from the `ast_editor` and from `compile` are remapped as well, with a note
  "transformed code line N: ...".
* `show="modified"`: line numbers of the modified code are kept and the modified code is
  registered in `linecache` under the pseudo file name `"<file> <syntax import module>"`, so
  tracebacks show **the modified code**. CLI flag: `--show-modified`.

## 4. Delegation: combining several syntaxes

A file can only have one `syntax import`. To combine syntaxes, write a new composite syntax module
that delegates:

```python
# mysyntax.py
from syntax_import import delegate_text, delegate_ast
from syntax_import.examples import pipe, unless

MODULES = [pipe, unless]          # the order is part of conflict resolution

def text_editor(text, original_text, context):
    return delegate_text(MODULES, text, original_text, context)

def ast_editor(tree, line_map, context):
    return delegate_ast(MODULES, tree, line_map, context)

# or in one line: text_editor, ast_editor = make_composite(pipe, unless)
```

`delegate_text` calls each sub-module's `text_editor` in turn: each receives the previous output,
the **same** `original_text` and a fresh sub-context; the line maps of all steps are composed
automatically and the result follows the `text_editor` contract. A `SyntaxError` raised by a
sub-module is converted to line numbers of the composite's input. `delegate_ast` calls the
`ast_editor`s in turn (`reverse=True` for reverse order), giving each sub-module back the context
it used in the text stage. Delegation can be nested.

Context received by a sub-module (these keys live under `context["__all__"]`; a sub-module's own data
goes under `context[__name__]`):

| Key (in `context["__all__"]`) | Meaning |
| --- | --- |
| `delegator` | name of the delegating composite module |
| `delegation_chain` | delegators from the outermost one down to the current composite |
| `index` / `modules` | index of the current sub-module / names of all sub-modules |
| `line_map` | `LineMap`: text received by this sub-module -> `original_text` |
| `previous_steps` | `DelegationStep`s of earlier steps (input, output, maps) |
| `parent_context` | the context the composite itself received |
| `shared` | a dict shared across all levels, for negotiation between modules |
| `stage` | `"text"` or `"ast"` |
| `__inject__` | the dict injected as `__syntax_import_variables__`; the same object at every level |
| `delegation` | (in the composite's own context) the `DelegationStep` records, used by `delegate_ast` |

### Resolving conflicts

* **Ordering**: in `examples/combo.py`, `unless` needs the colon on the same logical line while
  `pipe` allows `|>` continuation lines, so `pipe` must run before `unless` (the other order fails
  with "missing a colon").
* **Hooks**: `delegate_text(..., before=f, after=g)`
  * `before(index, module, text, sub_context)`: rewrite a sub-module's input before it runs;
  * `after(step)`: inspect / rewrite its output afterwards (`step` is a `DelegationStep`);
  * return `None` (unchanged), a `str` (same line structure) or `(str, line_map)` (new text -> text received by the hook).
  * `delegate_ast(..., before=, after=)` hooks take `(index, module, tree, sub_context)` and return a new tree or None.
* **Full control**: a composite module is itself an ordinary syntax module and may do anything
  before or after delegating.

## 5. Usage

Command line:

```bash
syntax-import file.spy [args...]          # sys.argv = ['file.spy', args...], __name__ == '__main__'
syntax-import --show-modified file.spy
syntax-import --dump file.spy             # print transformed code with "new line -> original line"; do not run
syntax-import --ext .xpy file.xpy         # extension recognized by the import hook (default .spy)
syntax-import --no-import-hook file.spy  # do not install the import hook
syntax-import --no-prepare file.spy       # ignore the startup config next to the file (section 10)
syntax-import --no-color file.spy         # disable color in tracebacks
```

The CLI applies the file's startup config if it has one (section 10), adds the script's directory to
`sys.path` and installs the import hook (a path hook in `sys.path_hooks`, see section 10), so a script can
`import` neighbouring `.spy` modules.

API:

```python
import syntax_import as si

si.run_file("a.spy", argv=["a.spy", "x"])        # returns the module namespace dict
si.run_source(code_str, "<snippet>")             # source string (registered in linecache)
code = si.compile_source(code_str, "a.spy")      # just the code object
res = si.transform(code_str, "a.spy", show="modified")  # new_text / line_map / tree / code / context
si.install_import_hook((".spy",))                # afterwards `import xxx` loads xxx.spy or xxx/__init__.spy
si.get_current_source()                          # inside an editor: current file and syntax module name
```

The import hook follows `sys.path` order; a regular `.py` module or package of the same name in
the same directory takes precedence.

## 6. Examples (`syntax_import/examples/`, installed with the package)

| File | Description |
| --- | --- |
| `unless.py` | text level: `unless cond:` -> `if not (cond):`, identity line map |
| `pipe.py` | text + AST level: `x \|> f` -> `f(x)`, `x \|> f(a, _)` -> `f(a, x)`; `\|>` continuation lines (fewer lines, non-identity line map); keeps its marker in `context[__name__]` and injects its statistics as `__syntax_import_variables__[__name__]["stats"]` |
| `combo.py` | composite module delegating to pipe and unless; shows an ordering conflict and an `after` hook |
| `*.spy` | scripts: `hello_unless`, `hello_pipe`, `hello_combo`, `error_demo` (traceback line mapping), `use_import_hook` + `mathutils`, `hello_prepare` (a startup config: `hello_prepare_syntax_prepare.json` and `prepare_lib/`, section 10) |

```bash
EX=$(python -c "import os, syntax_import.examples as e; print(os.path.dirname(e.__file__))")
syntax-import "$EX/hello_combo.spy"
syntax-import "$EX/error_demo.spy"     # traceback points at lines 13 and 5 of the original file
```

## 7. Tests

From a source checkout:

```bash
python -m unittest discover -s tests -t .      # the tests always import src/syntax_import
python -m pytest tests                          # the same tests under pytest
```

The GUI test classes are named `Gui*` (pytest marks them `gui`) and need a display, e.g. `xvfb-run` on Linux. CI
runs the suite through `.github/scripts/run_tests.py`, which reruns failed tests once and kills hung
ones; with `SYNTAX_IMPORT_STRICT_SKIPS=1` (set in CI) a skip that `tests/skip_policy.py` does not allow is a failure.

## 8. Limitations

* Before calling `text_editor` the framework scans for the directive with `tokenize`; if the custom
  syntax makes `tokenize` fail, the rest of the file is scanned line by line with a regex.
* In "original" mode, positions inside rewritten lines are only accurate to the line; the columns cover the whole line.

## 9. syntax_import.idle: an IDLE-like editor

```bash
python -m syntax_import.idle [file.spy]     # or: syntax-import-idle [file.spy]   (needs tkinter)
```

A small editor built from idlelib parts (`Percolator`, `ColorDelegator`, IDLE's theme and font) with
three steps, available from the toolbar and the *Run* menu:

| Step | Key | What it shows |
| --- | --- | --- |
| 1. To Python | F6 | the code produced by the syntax module's `text_editor` (directive blanked), colored with **plain** `idlelib.colorizer` for the running Python version; a left column maps every line to the original line. If `ast.parse` fails on it, the line is highlighted in both views. |
| 2. AST | F7 | side by side: `ast.parse(<to-python code>)` and the tree after the module's `ast_editor` (same context as the text stage, like `transform`), as `ast.dump(indent=2)`; changed / removed / added lines are highlighted, *Next difference* jumps between them; optional line/column attributes. |
| 3. Run | F5 | saves the file, then runs `python -m syntax_import <file> <args>` in a subprocess (like IDLE runs code in a separate process). `sys.argv[1:]` is the list on the *sys.argv* tab (filled with *Add sys.argv...*, see below). stdout/stderr, including the line-mapped and colored tracebacks of the CLI, appear in the *Output* pane; double-click a traceback line to jump to it; a line can be sent to stdin; *Stop* kills the program. |

Errors of steps 1 and 2 (directive errors, syntax errors raised by the editors, a module that
cannot be imported) are reported in the status bar and in a separate error pane (*Show error*, **F8**), and the
right line of the source is highlighted. An error in the file's startup config (section 10) is shown the same way.

**sys.path.** Folders can be added to `sys.path` on the *sys.path* tab (or *Options* menu) only by
choosing them in the folder dialog; there is no free-text entry. They are used by all three steps:
the worker process (below) that runs steps 1 and 2 and the coloring has the file's folder followed
by these folders in front of its `sys.path` (changing the list starts a new worker), and step 3
passes them in `PYTHONPATH` together with the folder of the `syntax_import` package the editor uses. The folders of
the file's startup config (section 10) are listed first, cannot be changed, and come before the file's folder.

**Toolbar.** On the left a frame holds the six step buttons in 3 rows x 2 columns (*1. To Python*,
*2. AST* / *3. Run*, *Stop* / *Show error*, *Clear cache*); on the right two buttons are stacked,
*Add sys.path folder...* above *Add sys.argv...*; between them a box shows the current `sys.argv[1:]`.
The toolbar needs about 700 px, so the whole window fits a 1024x768 screen. F5 (run), F6 (to python), F7 (AST), F8
(error view) and F9 (clear cache) are the shortcuts of the buttons.

**sys.argv[1:].** *Add sys.argv...* (toolbar, *Options* menu or the *sys.argv* tab) asks for a command
line, splits it into words and **appends** them after the arguments already in the list; clicking it
again appends again, it never replaces. Splitting follows the shell rules of `shlex`: spaces separate
words, single or double quotes group words (`"a b"` is one argument, `''` an empty one), and a backslash
escapes the next character; on Windows backslashes are literal, so `C:\dir\file.txt` survives. A
command line that cannot be split (for example an unterminated quote) is refused in the dialog, which
shows the arguments it will add as you type. The *sys.argv* tab lists every argument: *Up*, *Down* and
*Remove* act on the selected entries like on the *sys.path* tab, and *Clear sys.argv* (also in the
*Options* menu) removes all of them. Step 3 passes exactly this list, in this order, as `sys.argv[1:]`
and its header line in the Output pane prints it. The list is kept while the window is open (it is not
saved with the file).

**Titles in the lower tabs.** The description / title labels inside the lower tabs (the *To Python* info line, the *AST* info line, the two AST pane titles, the *sys.path* and *sys.argv* descriptions, the error pane title and the `sys.argv[1:]` box of the toolbar) wrap their text to the available width, so nothing is cut off when the window is narrow or resized.

**Status bar.** The bottom bar shows status messages on the left and, in a fixed field on the right, the cursor position of the user source (`Ln <line>, Col <column>`). It is updated when the cursor moves by keyboard, mouse click, selection or an edit, and stays visible at every window size. Long status messages wrap in a narrow window instead of being cut off.

**Find / Replace.** The pane that was clicked (or focused) last is the one that is searched; only the
user source, the *To Python* pane and the two *AST* panes can be searched, the *Output*, *Error* and
line-map panes show a message in the status bar instead. Replacing is possible only in the user source
editor; for the other panes *Replace* and *Replace all* are disabled. All matches are highlighted, the
current one is selected, and the read-only panes stay read-only.

| Key | Action |
| --- | --- |
| Ctrl+F | open the *Find / Replace* window for the clicked pane (a single-line selection becomes the query) |
| F3 / Shift+F3 | next / previous match (opens the window if there is no query yet) |
| Ctrl+H | open the window with the focus on *Replace with* (replace works in the user source only) |
| Enter / Shift+Enter in *Find* | next / previous match; Esc closes the window |

**macOS.** The shortcuts use the Command key instead of Ctrl: Cmd+F (find), Cmd+G / Cmd+Shift+G (next /
previous match), Option+Cmd+F (replace, because Cmd+H hides the application on macOS, as in IDLE), Cmd+N /
Cmd+O / Cmd+S / Cmd+Shift+S (file), and Cmd+C / Cmd+A in the read-only panes (copy, select all). The Ctrl
variants keep working. F3 / Shift+F3 are the same everywhere.

Modes: *Plain text*; *Wildcard* (`*` any characters within a line, `?` one character); *Regular
expression* (Python `re` syntax with `MULTILINE`, so `^` and `$` match at every line; the replacement may use
`\1` or `\g<name>`, an invalid pattern or template is reported in the window, never raised). Options: *Match
case* (off by default), *Whole word*, *Wrap around*. *Replace* replaces the selected match and moves to
the next one; *Replace all* replaces every match in one undo step (Ctrl+Z). Replacing goes through the
editor like typing, so the coloring and the title follow, and a stale step-2 failure mark is dropped.

**Coloring with `colorize_pattern`.** The worker process imports the module named by the
directive and, if it exports `colorize_pattern(patterns, tags)` (section 2), calls it and sends the collected patterns and tags
back as data; the editor compiles them and joins them **in front of** idlelib's own pattern, so extension rules win and everything else is
colored exactly like IDLE. A group without a `tags` entry uses its own name as tag (as in
idlelib). Tag names IDLE knows (`KEYWORD`, `BUILTIN`, `STRING`, `COMMENT`, `DEFINITION`, ...) use
the theme's colors; any other tag name (e.g. `SYNTAX_EXT`) gets a color of its own. Group names that
clash with idlelib's or another module's groups are renamed automatically. A module without
`colorize_pattern` (or whose hook fails; the problem is shown in the status bar) simply gets
plain Python coloring. The word `syntax` of the directive line is colored as a keyword. A composite
module colors its sub-modules' syntax by calling their hooks (see `examples/combo.py`); the examples
color `|>` (`SYNTAX_EXT`) and `unless` (`KEYWORD`).

The tkinter-free logic (steps, sys.path handling, argument splitting, pattern collection) is in
`syntax_import.idle.model`; the worker process and its protocol are `syntax_import.idle.worker`,
`client` and `protocol`. They are covered by `tests/test_idle.py` and `tests/test_idle_worker.py`.

**Traceback colors and the Output pane.** On Python 3.13+ the CLI passes `colorize` to
`traceback.print_exception()` explicitly: `False` with `--no-color`, when `NO_COLOR` is set or
`PYTHON_COLORS=0`; otherwise colors only if stderr is a color terminal (or `FORCE_COLOR` /
`PYTHON_COLORS=1` asks for them). Redirected or piped output is therefore not colorized. (Before
3.13 tracebacks are never colored, and `colorize` is not passed.) The editor starts the program
with `--no-color`, `NO_COLOR=1` and `PYTHON_COLORS=0`, and the *3. Output* pane shows plain text:
any ANSI escape sequence that still arrives (e.g. printed by the program itself) is removed. The
line-mapped traceback and double-click-to-jump still work.

**Read-only but copyable panes.** The lower display panes (To Python, its line-map column, both AST
panes, Output, and the error pane) cannot be edited: typing, paste, cut, delete and undo are
ignored. Text can still be selected, copied with Ctrl+C / Ctrl+Insert or the right-click menu
(*Copy*, *Select All*), selected completely with Ctrl+A, and moved through with the keyboard.
The stdin box of the Output tab stays editable. In the *3. Output* pane (everything a run prints to stdout and stderr, the run header and the exit
status line), Copy (Ctrl+C, Ctrl+Insert, right-click *Copy*) copies the selection, or the whole output
when nothing is selected; *Copy all output* (button next to the stdin box, or the right-click menu)
always copies the whole output. A selection stays visible when the pane loses the keyboard focus, and
is kept while new output is appended. Double-clicking a traceback line of the current file jumps to
that line; on any other line a double-click selects the word as usual. Starting a run moves the
keyboard focus to the Output pane. The window opens large enough for the whole toolbar (at least
about 1200x800, at most 90% of the screen, centered) and cannot be made narrower than the toolbar.

**Transformation errors.** When step 1 (directive, importing the syntax module, `text_editor`, or
`ast.parse` of its result) or step 2 fails, the full error -- step and stage, location, exception
type and message, and the traceback for non-syntax errors -- is shown as plain red text in a separate
*Error* pane. That pane has no colorizer and never parses or colors its content; the text never
contains ANSI escapes (`traceback.format_exception(..., colorize=False)` on 3.13+). By default the
error pane replaces the lower notebook (the normal To Python / AST / Output / sys.path / sys.argv panes are
hidden). *View > Errors hide the normal panes* turns this off: the error is then only announced by the
enabled *Show error* button. Switch between the error view and the normal view with that button,
*View > Show error view* or **F8**. A successful transformation clears the error and returns to the
normal view. The error line in the source editor is still highlighted. Errors raised while the
program runs (step 3) stay in the Output pane.

**Step 2 fails although step 1 succeeded.** If `ast_editor` fails, the To Python view still gets
the converted code (also when step 2 was started directly), and *To Python* (F6) or switching back to
the normal view shows it, even if the error pane had hidden the normal panes. The lines of the error
get a red background in the To Python pane, and **all** corresponding lines of the original source are
highlighted in the editor with the usual error highlight (a to-python line can stand for several
source lines, e.g. pipe continuation lines joined by `|>`). The location in the to-python code is
found as follows: a `SyntaxError` raised by `ast_editor` uses its own `lineno .. end_lineno`
(before it is mapped to the source); any other exception uses the AST node the failing code was
working on -- in the deepest traceback frame outside `syntax_import`, a local named `node` if it
is an AST node with a line, otherwise any local that is such a node; frames are tried from the
deepest one upwards. If no location can be found, the code is shown without marks. These marks stay
while *To Python* is clicked again for the unchanged text; they are removed by a successful step, by
editing the source, by *Clear cache* and by replacing the text. A step-1 error marks only its own line.

**The worker process.** The editor itself never imports a syntax module. Steps 1 and 2 and the
`colorize_pattern` collection run in one long-lived worker process
(`python -m syntax_import.idle.worker`, same interpreter, with the file's folder, the extra
`sys.path` folders and the editor's `syntax_import` in front of its `sys.path`). The editor talks to it
over its stdin / stdout with length-prefixed JSON messages carrying request ids; whatever a syntax
module prints is captured (`print()` output comes back with the response, everything else goes to
the worker's stderr), so it never disturbs the channel. Results come back as plain data (code, line
map, tree dumps, patterns), and errors keep their labels: step 1 (directive, syntax module,
`text_editor`, `ast.parse`) or step 2 (`ast_editor`), formatted as plain text.

The worker keeps the syntax modules it imported and its own step-1 cache: step 2 (F7) reuses the
result of step 1 for the same text and file, and only runs step 1 again if they changed. Because
`ast_editor` may modify the tree or the context, each step 2 gets a freshly parsed tree and a copy of
the cached context (containers, including `context["__all__"]["__inject__"]`, are copied; modules,
functions and classes are shared), so repeated step 2 runs give the same result. The editor replaces
the worker by a new process (the old one is killed) instead of trying to un-import anything:

* **Clear cache** (toolbar button, *Run > Clear cache*, **F9**): new worker, so every syntax module
  is imported from disk again; the To Python / AST views and the error pane are cleared, the
  coloring is refreshed and the status bar shows the new worker's process id;
* **the edited file's code changed** since the worker last processed it (steps 1 and 2): the next
  step starts a new worker first. Only the edited file is compared; a change of a syntax module's
  own file is picked up by the next change of the edited file or by *Clear cache*. Coloring requests
  while typing do not count as processing and do not restart the worker;
* **the sys.path folders (or the file's folder) changed**, or **the file's startup config changed** (section 10);
* **the worker crashed or hung**: a request that gets no answer within 30 seconds (10 for
  coloring) kills the worker; the failure (with the worker's last stderr output) is shown in the
  error pane as stage "worker", and the next request starts a new worker.

The worker exits when its stdin is closed, so it never outlives the editor; closing the window
stops it. Step 3 (Run) does not use the worker: it saves the file and runs
`python -m syntax_import` in a new subprocess, which transforms the saved file from scratch.

## 10. Startup config (`<name>_syntax_prepare.json`)

A file that is run as the main program may have a startup config next to it: for `script.spy` it is
`script_syntax_prepare.json` in the same folder (the file name without its extension, followed by
`_syntax_prepare.json`). It is a JSON object with two optional keys:

```json
{
    "paths": ["lib", "../shared", "$(git rev-parse --show-toplevel)/tools"],
    "run": [
        {"module": "mysetup", "func": "init"},
        {"module": "pkg.helpers", "func": "Registry.default.load"}
    ]
}
```

* **`paths`** — an array of strings: folders put in front of `sys.path`, in this order, before the
  script's own folder (duplicates are dropped, the first one wins). A relative path is relative to the
  folder of the JSON file, not to the current directory. Every result is normalised and made absolute.
* **A base from a command:** an item that starts with `$(command)` runs the command in a shell
  (`/bin/sh`, or `cmd.exe` on Windows) with the JSON file's folder as its working directory; the first
  non-empty line of its standard output, stripped, is the base (relative to the JSON file's folder if
  it is not absolute). What follows the closing parenthesis must be empty or start with `/` (or `\`)
  and is joined onto the base: `"$(git rev-parse --show-toplevel)/tools"`. Parentheses inside the
  command must be balanced (quoted ones do not count). `$$(` at the start of an item stands for a
  literal `$(`. A command that exits with a non-zero code, prints nothing, or does not finish within 30
  seconds (it is then stopped with everything it started) is an error that shows its standard error output.
* **`run`** — an array of objects with the string keys `module` and `func` (no other keys). Each module is
  imported, the dotted name `func` is looked up one attribute at a time (`"Registry.default.load"` is
  `module.Registry.default.load`) and the result is called without arguments. The entries run in order,
  after `paths` were applied and before the file is transformed, so a syntax module can live in one of
  the `paths` folders and can rely on what `run` set up.

Errors name the JSON file and the failing entry (for example `run[1] (module 'mysetup', func 'init')`):
invalid JSON, a duplicate or unknown key, a wrong type, an empty path, a name that is not a dotted
name, a failing command, a module or attribute that cannot be found, an attribute that is not callable,
and an exception raised by the call (with its traceback).

**Where it applies.** Only to the file that is run as the main program:

* the CLI (`syntax-import file.spy` / `python -m syntax_import file.spy`); a config error is printed and
  the exit code is 1; `--no-prepare` ignores the config;
* `syntax_import.run_file(path, prepare=True)` (`prepare=False` is the default), and
  `syntax_import.apply_prepare(path)` on its own; errors raise `syntax_import.PrepareError`;
* the editor (`syntax_import.idle`): steps 1 and 2 and the coloring (in the worker process) and step 3
  (which runs the CLI).

Importing a `.spy` module through the import hook does **not** apply that module's own config: an import
never changes `sys.path` or runs commands as a side effect.

**Cache.** Resolved paths are cached per JSON file, its modification time and size, and item, so a
command runs again only when the file changed. Failures are not cached.

**In the editor.** The editor reads the config of the edited file and computes its paths itself (the
commands run in the editor process; no syntax module is imported there), passes them to the worker, and
the worker calls the `run` entries when it starts. Errors are shown in the error pane as
*Startup config error (config / paths / run)*, not as errors of step 1 or 2; while the config has an
error, steps 1 and 2 show that error. The config's folders are listed at the top of the *sys.path* tab,
marked `[startup config]`: they cannot be removed or moved (*Remove*, *Up* and *Down* are disabled for
them), a folder chosen with the folder dialog cannot duplicate them, and the other folders always come
after them (nothing can be moved above them). Folders are still added only with the folder dialog.
*Clear cache* (**F9**) forgets the computed paths (the commands run again) and starts a new worker; a
change of the JSON file also starts a new worker, like a change of the file's code. Step 3 runs the CLI,
which applies the config again in the new process.

**Example:** `syntax_import/examples/hello_prepare.spy` with `hello_prepare_syntax_prepare.json` puts
`prepare_lib` in front of `sys.path` and calls `greetings.Greeter.setup` before the script runs:

```bash
syntax-import "$EX/hello_prepare.spy"      # hello from the startup config
```

### The import hook lives in `sys.path_hooks`

`install_import_hook()` inserts one path hook at `sys.path_hooks[0]` (nothing is put in
`sys.meta_path`): for each folder it creates a `FileFinder` with the standard loaders (extension
modules, `.py`, `.pyc`) followed by the syntax loader for the installed extensions, and it clears the
cached finders of folders in `sys.path_importer_cache`. `uninstall_import_hook()` removes the hook
when no configuration is left (and clears those cached finders). Installing and uninstalling are
idempotent; `install_import_hook()` returns a `SyntaxImportFinder`, the object that describes one
installed configuration (it is not a `sys.meta_path` entry). The import rules: `sys.path` order across
folders, a regular `.py` module or package of the same name wins within a folder, and
`pkg/__init__.spy` does not hide a `pkg.py` next to it. Like `.py` files, `.spy` files are found through
the finder's directory cache: a file created while the program runs may need
`importlib.invalidate_caches()`, and names are matched case-sensitively (as for `.py` files) also on
Windows.

## License

MIT
