"""Tk-independent logic of :mod:`syntax_import.idle`.

Everything here can be used (and is unit-tested) without a display:

* :class:`SysPathEntries` / :func:`import_environment` -- extra ``sys.path`` folders that apply to the
  transform / AST steps (in this process) and to the run step (via ``PYTHONPATH``);
* :func:`run_text_stage` -- step 1, "to python": the code produced by the syntax module's ``text_editor``;
* :func:`run_ast_stage` -- step 2: ``ast.parse`` of that code next to the tree returned by ``ast_editor``;
* :func:`build_run_command` / :func:`split_args` -- step 3: run the file in a subprocess with ``sys.argv``;
* :func:`collect_colorize_patterns` / :func:`build_colorizer_prog` -- ``colorize_pattern`` support;
* :func:`strip_ansi` / :class:`AnsiStripper`, :func:`parse_traceback_location` -- helpers for the output pane;
* :func:`step_to_python` / :func:`step_ast` -- steps 1 and 2 as ``(result, StepError or None)``, and
  :func:`format_transform_error` -- the plain-text (never colorized) error report of a failed transformation.
"""

import ast
import contextlib
import copy
import difflib
import importlib
import os
import re
import shlex
import sys
import types
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union

from .. import core
from ..core import (
    CurrentSource,
    Directive,
    call_ast_editor,
    call_text_editor,
    load_syntax_module,
    new_context,
    parse_directive,
    remap_syntax_error,
)
from ..linemap import LineMap

__all__ = [
    "SysPathEntries", "ArgvEntries", "import_environment", "ToPythonResult", "AstComparison", "run_text_stage",
    "run_ast_stage", "dump_tree", "diff_marks", "ColorizeSpec", "DIRECTIVE_PATTERN",
    "collect_colorize_patterns", "build_colorizer_prog", "syntax_modules_for_coloring",
    "split_args", "package_root", "build_run_command", "strip_ansi", "AnsiStripper",
    "parse_traceback_location", "format_transform_error", "error_location", "step_to_python", "step_ast",
    "step_ast_from", "Step1Cache",
]

UNTITLED = "<untitled>"


# --------------------------------------------------------------------------- sys.path
def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


class SysPathEntries:
    """Ordered, de-duplicated list of extra ``sys.path`` folders.

    The GUI only adds entries chosen with a folder dialog; this class additionally insists that
    every entry is an existing directory.

    The folders of the file's startup config (``<name>_syntax_prepare.json``) are the *locked*
    entries (:meth:`set_locked`): they always come first, cannot be removed or moved, and a folder
    equal to one of them cannot be added. :attr:`entries`, iteration and :meth:`move` /
    :meth:`remove_at` only concern the user's own entries, which always come after the locked ones
    (:attr:`all_entries` is both lists in that order).
    """

    def __init__(self, entries: Iterable[str] = ()):
        self._entries: List[str] = []
        self._locked: List[str] = []
        for e in entries:
            self.add(e)

    def set_locked(self, paths: Iterable[str]) -> List[str]:
        """Replace the locked entries; user entries equal to one of them are dropped (and returned)."""
        locked: List[str] = []
        for p in paths:
            norm = os.path.normpath(os.path.abspath(p))
            if _key(norm) not in {_key(x) for x in locked}:
                locked.append(norm)
        self._locked = locked
        keys = {_key(x) for x in locked}
        dropped = [e for e in self._entries if _key(e) in keys]
        self._entries = [e for e in self._entries if _key(e) not in keys]
        return dropped

    @property
    def locked(self) -> List[str]:
        return list(self._locked)

    def is_locked(self, path: str) -> bool:
        return bool(path) and _key(path) in {_key(x) for x in self._locked}

    @property
    def all_entries(self) -> List[str]:
        return self._locked + self._entries

    def add(self, path: str) -> bool:
        """Add a folder (made absolute) after the others; return False if it is already present
        (also as a locked entry)."""
        if not path or not os.path.isdir(path):
            raise ValueError("not an existing folder: %r" % (path,))
        norm = os.path.normpath(os.path.abspath(path))
        if any(_key(e) == _key(norm) for e in self._entries + self._locked):
            return False
        self._entries.append(norm)
        return True

    def remove(self, path: str) -> None:
        """Remove a user entry (a locked entry stays)."""
        self._entries = [e for e in self._entries if _key(e) != _key(path)]

    def remove_at(self, index: int) -> str:
        """Remove the user entry at ``index`` (an index into :attr:`entries`)."""
        return self._entries.pop(index)

    def move(self, index: int, delta: int) -> int:
        """Move entry ``index`` by ``delta`` positions; return its new index."""
        new = max(0, min(len(self._entries) - 1, index + delta))
        item = self._entries.pop(index)
        self._entries.insert(new, item)
        return new

    def clear(self) -> None:
        self._entries.clear()

    @property
    def entries(self) -> List[str]:
        return list(self._entries)

    def __iter__(self) -> Iterator[str]:
        return iter(list(self._entries))

    def __len__(self) -> int:
        return len(self._entries)


class ArgvEntries:
    """Ordered list of the arguments of the program (the final `sys.argv[1:]`).

    Unlike :class:`SysPathEntries` duplicates are allowed (`-v -v`) and every entry is an
    arbitrary string. The GUI fills it with the words of a command line (see :func:`split_args`)."""

    def __init__(self, entries: Iterable[str] = ()):
        self._entries: List[str] = []
        self.extend(entries)

    def extend(self, args: Iterable[str]) -> int:
        """Append `args` in order; return how many were added."""
        new = list(args)
        for a in new:
            if not isinstance(a, str):
                raise TypeError("arguments must be strings, not %r" % (type(a).__name__,))
        self._entries.extend(new)
        return len(new)

    def add_command_line(self, text: str, windows: Optional[bool] = None) -> List[str]:
        """Split `text` with :func:`split_args` and append the words; return them. Raises
        `ValueError` (nothing is added) for e.g. an unterminated quote."""
        words = split_args(text, windows)
        self.extend(words)
        return words

    def remove_at(self, index: int) -> str:
        return self._entries.pop(index)

    def move(self, index: int, delta: int) -> int:
        """Move entry `index` by `delta` positions; return its new index."""
        new = max(0, min(len(self._entries) - 1, index + delta))
        item = self._entries.pop(index)
        self._entries.insert(new, item)
        return new

    def clear(self) -> None:
        self._entries.clear()

    @property
    def entries(self) -> List[str]:
        return list(self._entries)

    def __iter__(self) -> Iterator[str]:
        return iter(list(self._entries))

    def __len__(self) -> int:
        return len(self._entries)


def _under(path: Optional[str], roots: Sequence[str]) -> bool:
    if not path:
        return False
    p = _key(path)
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


# The worker process (syntax_import.idle.worker) keeps imported syntax modules: it is replaced by a
# new process instead when they may have changed. In-process callers forget them after each step.
FORGET_IMPORTED = True


@contextlib.contextmanager
def import_environment(extra_paths: Iterable[str] = (), script_dir: Optional[str] = None):
    """Temporarily put ``script_dir`` and then ``extra_paths`` in front of ``sys.path`` (the same
    order the CLI subprocess sees), and afterwards forget modules imported from those folders so
    an edited syntax module is re-imported by the next step."""
    front: List[str] = []
    for p in ([script_dir] if script_dir else []) + list(extra_paths):
        if p and _key(p) not in {_key(x) for x in front}:
            front.append(os.path.normpath(os.path.abspath(p)))
    saved_path = list(sys.path)
    before = set(sys.modules)
    sys.path[:0] = front
    importlib.invalidate_caches()
    try:
        yield front
    finally:
        sys.path[:] = saved_path
        roots = [_key(p) for p in front] if FORGET_IMPORTED else []
        for name in set(sys.modules) - before:
            mod = sys.modules.get(name)
            if name == "syntax_import" or name.startswith("syntax_import."):
                continue
            if _under(getattr(mod, "__file__", None), roots):
                del sys.modules[name]


# --------------------------------------------------------------------------- step 1: to python
@dataclass
class ToPythonResult:
    """Result of :func:`run_text_stage` (step 1)."""

    filename: str
    source: str
    text: str                        # source with the directive blanked (input of text_editor)
    directive: Optional[Directive]
    module: Optional[types.ModuleType]
    new_text: str                    # the "to python" code (output of text_editor)
    line_map: LineMap                # new_text line -> source line
    context: Dict[str, Any]
    parse_error: Optional[SyntaxError] = None          # ast.parse(new_text) failed (lines of new_text)
    mapped_parse_error: Optional[SyntaxError] = None   # the same error mapped to the source file

    @property
    def module_name(self) -> Optional[str]:
        return self.directive.module_name if self.directive else None

    def mapping_rows(self) -> List[Tuple[int, Optional[int]]]:
        """``(new line, original line or None)`` for every line of :attr:`new_text`."""
        n = len(self.new_text.splitlines()) or 1
        return [(i, self.line_map.get(i)) for i in range(1, n + 1)]


def _text_stage(source: str, filename: str) -> ToPythonResult:
    directive, text = parse_directive(source, filename)
    if directive is None:
        res = ToPythonResult(filename, source, text, None, None, source, LineMap.identity(), new_context())
    else:
        mod = load_syntax_module(directive.module_name, filename, directive.lineno)
        context = new_context()
        token = core._current.set(CurrentSource(filename, directive.module_name))
        try:
            new_text, line_map = call_text_editor(mod, text, text, context, filename)
        finally:
            core._current.reset(token)
        res = ToPythonResult(filename, source, text, directive, mod, new_text, line_map, context)
    try:
        ast.parse(res.new_text, "<to python>")
    except SyntaxError as exc:
        res.parse_error = exc
        res.mapped_parse_error = remap_syntax_error(
            exc, res.line_map, core._lines(res.new_text), core._lines(source), filename)
    return res


def _script_dir(filename: str) -> Optional[str]:
    if filename and os.path.isfile(filename):
        return os.path.dirname(os.path.abspath(filename))
    return None


def run_text_stage(source: Union[str, bytes], filename: str = UNTITLED,
                   extra_paths: Iterable[str] = ()) -> ToPythonResult:
    """Step 1 ("to python"): validate the directive, import the syntax module (looking in the
    file's folder and ``extra_paths`` too) and return the code its ``text_editor`` produced.

    Errors of the directive / the text_editor propagate (``SyntaxError`` positions refer to the
    source file); a ``SyntaxError`` of ``ast.parse`` on the produced code is stored in the result.
    """
    source = core._decode(source)
    with import_environment(extra_paths, _script_dir(filename)):
        return _text_stage(source, filename)


# --------------------------------------------------------------------------- step 2: AST
def dump_tree(tree: ast.AST, include_attributes: bool = False) -> str:
    return ast.dump(tree, indent=2, include_attributes=include_attributes)


def diff_marks(a: Sequence[str], b: Sequence[str]) -> Tuple[Dict[int, str], Dict[int, str], List[Tuple[int, int]]]:
    """Compare two lists of lines. Returns ``(marks_a, marks_b, hunks)`` where marks map 1-based
    line numbers to ``"changed"``, ``"removed"`` (only in a) or ``"added"`` (only in b), and hunks
    are the ``(line in a, line in b)`` starts of each difference."""
    marks_a: Dict[int, str] = {}
    marks_b: Dict[int, str] = {}
    hunks: List[Tuple[int, int]] = []
    sm = difflib.SequenceMatcher(None, list(a), list(b), autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        hunks.append((i1 + 1, j1 + 1))
        kind_a = "changed" if tag == "replace" else "removed"
        kind_b = "changed" if tag == "replace" else "added"
        for i in range(i1, i2):
            marks_a[i + 1] = kind_a
        for j in range(j1, j2):
            marks_b[j + 1] = kind_b
    return marks_a, marks_b, hunks


@dataclass
class AstComparison:
    """Result of :func:`run_ast_stage` (step 2)."""

    to_python: ToPythonResult
    before: ast.Module               # ast.parse(to_python.new_text)
    after: ast.Module                # the tree returned by the syntax module's ast_editor
    include_attributes: bool = False
    before_dump: str = ""
    after_dump: str = ""
    marks_before: Dict[int, str] = field(default_factory=dict)
    marks_after: Dict[int, str] = field(default_factory=dict)
    hunks: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.hunks)


def _clone(obj: Any, memo: Optional[Dict[int, Any]] = None) -> Any:
    """Deep copy of the context that shares objects which cannot or must not be copied: modules,
    functions, classes, and anything else that refuses to be copied. Containers are copied, so
    mutations by ``ast_editor`` never reach the cached step-1 context (including ``__inject__``)."""
    if memo is None:
        memo = {}
    if id(obj) in memo:
        return memo[id(obj)]
    if isinstance(obj, (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, type)) \
            or (callable(obj) and not isinstance(obj, (dict, list, tuple, set))):
        return obj
    if isinstance(obj, dict):
        out: Any = {}
        memo[id(obj)] = out
        for k, v in obj.items():
            out[_clone(k, memo)] = _clone(v, memo)
        return out
    if isinstance(obj, list):
        out = []
        memo[id(obj)] = out
        out.extend(_clone(v, memo) for v in obj)
        return out
    if isinstance(obj, tuple):
        items = [_clone(v, memo) for v in obj]
        out = tuple(items) if type(obj) is tuple else type(obj)(*items)
        memo[id(obj)] = out
        return out
    if isinstance(obj, (set, frozenset)):
        out = type(obj)(_clone(v, memo) for v in obj)
        memo[id(obj)] = out
        return out
    if isinstance(obj, (str, bytes, int, float, complex, bool, type(None))):
        return obj
    try:
        out = copy.deepcopy(obj, memo)
    except Exception:  # noqa: BLE001 - not copyable: share it
        out = obj
    memo[id(obj)] = out
    return out


def run_ast_stage(to_python: ToPythonResult, include_attributes: bool = False,
                  extra_paths: Iterable[str] = ()) -> AstComparison:
    """Step 2 on a step-1 result: compare ``ast.parse(new_text)`` with the tree produced by the
    syntax module's ``ast_editor`` (called with the context of the text stage, like
    :func:`syntax_import.transform`). Positions of both trees refer to the "to python" code.

    The tree given to ``ast_editor`` is freshly parsed and the context is a copy
    (:func:`_clone`), so the cached step-1 result is never modified and repeated runs give the
    same result. Raises the (mapped) parse error if step 1's ``ast.parse`` failed, and whatever
    ``ast_editor`` raises."""
    tp = to_python
    filename, source = tp.filename, tp.source
    if tp.parse_error is not None:
        raise tp.mapped_parse_error or tp.parse_error
    before = ast.parse(tp.new_text, "<to python>")
    after = ast.parse(tp.new_text, "<to python>")
    if tp.module is not None:
        context = _clone(tp.context)
        with import_environment(extra_paths, _script_dir(filename)):
            token = core._current.set(CurrentSource(filename, tp.module_name or "?"))
            try:
                after = call_ast_editor(tp.module, after, tp.line_map, context)
            except SyntaxError as exc:
                if exc.lineno:
                    mapped = remap_syntax_error(exc, tp.line_map, core._lines(tp.new_text),
                                                core._lines(source), filename)
                    # the location in the to-python code, before it was mapped to the source
                    mapped._tp_location = (exc.lineno, getattr(exc, "end_lineno", None))
                    raise mapped from None
                raise
            finally:
                core._current.reset(token)
        ast.fix_missing_locations(after)
    cmp = AstComparison(tp, before, after, include_attributes)
    cmp.before_dump = dump_tree(before, include_attributes)
    cmp.after_dump = dump_tree(after, include_attributes)
    cmp.marks_before, cmp.marks_after, cmp.hunks = diff_marks(
        cmp.before_dump.splitlines(), cmp.after_dump.splitlines())
    return cmp



# --------------------------------------------------------------------------- coloring
# "syntax" of the directive line is colored like a keyword (``import`` already is one)
DIRECTIVE_PATTERN = r"^[ \t]*(?P<SI_DIRECTIVE>syntax)(?=[ \t]+import\b)"


@dataclass
class ColorizeSpec:
    """Patterns / tags collected from syntax modules' ``colorize_pattern``."""

    patterns: List[str] = field(default_factory=list)
    tags: Dict[str, str] = field(default_factory=dict)      # group name -> tag
    sources: List[str] = field(default_factory=list)        # modules that contributed
    skipped: List[str] = field(default_factory=list)        # modules without colorize_pattern
    errors: List[str] = field(default_factory=list)         # broken colorize_pattern / patterns

    @property
    def extra_tags(self) -> List[str]:
        return sorted(set(self.tags.values()))


def _base_prog():
    from idlelib import colorizer   # imported lazily: idlelib pulls in tkinter
    # prog_group_name_to_tag (soft keywords etc.) exists since Python 3.10; before that every group of
    # idlelib's pattern is its own tag name
    return colorizer.prog, dict(getattr(colorizer, "prog_group_name_to_tag", {}))


def _rename_group(pattern: str, old: str, new: str) -> str:
    pattern = pattern.replace("(?P<%s>" % old, "(?P<%s>" % new)
    return pattern.replace("(?P=%s)" % old, "(?P=%s)" % new)


def collect_colorize_patterns(modules: Iterable[Any], include_directive: bool = True,
                              base_groups: Optional[Iterable[str]] = None) -> ColorizeSpec:
    """Call ``colorize_pattern(patterns, tags)`` of every module that defines it.

    * modules without the function are skipped (base Python coloring still applies);
    * every pattern must compile on its own (with idlelib's flags) and contain a named group; a
      group without an entry in ``tags`` uses its own name as tag (same rule as
      ``idlelib.colorizer``);
    * group names that collide with idlelib's groups or another module's are renamed
      (``NAME`` -> ``NAME_2`` ...), so modules never need to coordinate their names.
    """
    spec = ColorizeSpec()
    if base_groups is None:
        prog, _ = _base_prog()
        base_groups = prog.groupindex
    used = set(base_groups)
    flags = re.MULTILINE | re.DOTALL
    if include_directive:
        spec.patterns.append(DIRECTIVE_PATTERN)
        spec.tags["SI_DIRECTIVE"] = "KEYWORD"
        used.add("SI_DIRECTIVE")
    for mod in modules:
        name = getattr(mod, "__name__", repr(mod))
        fn = getattr(mod, "colorize_pattern", None)
        if not callable(fn):
            spec.skipped.append(name)
            continue
        patterns: List[Any] = []
        tags: Dict[str, Any] = {}
        try:
            fn(patterns, tags)
        except Exception as exc:  # noqa: BLE001 - a broken hook must not break the editor
            spec.errors.append("%s.colorize_pattern() raised %s: %s" % (name, type(exc).__name__, exc))
            continue
        accepted = 0
        for pat in patterns:
            if not isinstance(pat, str):
                spec.errors.append("%s: pattern %r is not a str" % (name, pat))
                continue
            try:
                groups = list(re.compile(pat, flags).groupindex)
            except re.error as exc:
                spec.errors.append("%s: invalid pattern %r: %s" % (name, pat, exc))
                continue
            if not groups:
                spec.errors.append("%s: pattern %r has no named group" % (name, pat))
                continue
            for g in groups:
                tag = tags.get(g, g)
                if not isinstance(tag, str) or not tag:
                    spec.errors.append("%s: tag of group %r must be a non-empty str" % (name, g))
                    tag = g
                new = g
                n = 2
                while new in used:
                    new = "%s_%d" % (g, n)
                    n += 1
                if new != g:
                    pat = _rename_group(pat, g, new)
                used.add(new)
                spec.tags[new] = tag
            spec.patterns.append(pat)
            accepted += 1
        if accepted:
            spec.sources.append(name)
    return spec


def build_colorizer_prog(spec: ColorizeSpec):
    """Join the extension patterns (first, so they win) with idlelib's own pattern.

    Returns ``(prog, group_to_tag)`` for a ``ColorDelegator``."""
    prog, group_to_tag = _base_prog()
    if not spec.patterns:
        return prog, group_to_tag
    # extension patterns are validated with MULTILINE | DOTALL (see collect_colorize_patterns), so the
    # joined pattern needs them too; idlelib before 3.10 compiles its own pattern with re.S only
    combined = re.compile("|".join(spec.patterns + [prog.pattern]), prog.flags | re.MULTILINE | re.DOTALL)
    group_to_tag.update(spec.tags)
    return combined, group_to_tag


def syntax_modules_for_coloring(source: str, filename: str = UNTITLED,
                                extra_paths: Iterable[str] = ()
                                ) -> Tuple[Optional[str], List[Any], Optional[str]]:
    """Return ``(module name, [module], error)`` for the file's ``syntax import`` directive.

    The module is imported like the transform step would import it; failures are reported as a
    message instead of raising (coloring then falls back to plain Python)."""
    try:
        directive, _ = parse_directive(source, filename)
    except SyntaxError as exc:
        return None, [], "directive: %s" % exc.msg
    except Exception as exc:  # noqa: BLE001 - e.g. tokenize trouble
        return None, [], str(exc)
    if directive is None:
        return None, [], None
    try:
        with import_environment(extra_paths, _script_dir(filename)):
            mod = load_syntax_module(directive.module_name, filename, directive.lineno)
    except Exception as exc:  # noqa: BLE001
        return directive.module_name, [], str(exc)
    return directive.module_name, [mod], None


# --------------------------------------------------------------------------- step 3: run
def split_args(text: str, windows: Optional[bool] = None) -> List[str]:
    """Split an argument string like a shell (quotes group words). On Windows backslashes are
    kept literally so that ``C:\\dir\\file`` survives."""
    if windows is None:
        windows = os.name == "nt"
    lex = shlex.shlex(text, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    if windows:
        lex.escape = ""
    return list(lex)


def package_root() -> str:
    """The folder that contains the ``syntax_import`` package used by this process."""
    pkg = sys.modules[__name__.rsplit(".", 2)[0]]
    return os.path.dirname(os.path.dirname(os.path.abspath(pkg.__file__)))


def build_run_command(path: str, argv: Sequence[str] = (), extra_paths: Iterable[str] = (),
                      python: Optional[str] = None, color: bool = False,
                      base_env: Optional[Dict[str, str]] = None) -> Tuple[List[str], Dict[str, str], str]:
    """Return ``(cmd, env, cwd)`` to run ``path`` with ``python -m syntax_import``.

    ``sys.argv`` of the program is ``[path, *argv]``; ``PYTHONPATH`` gets ``extra_paths`` (after
    the script folder, which the CLI inserts itself) followed by the folder of this very
    ``syntax_import`` package, so the subprocess uses the same version as the GUI.

    The output goes to the IDLE Output pane, not to a terminal, so by default (``color=False``) the
    child is started with ``--no-color`` and ``NO_COLOR=1`` / ``PYTHON_COLORS=0`` (and without
    ``FORCE_COLOR``): its tracebacks and other output carry no ANSI escapes."""
    python = python or sys.executable
    if os.path.basename(python).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(python), "python.exe")
        if os.path.isfile(console):
            python = console
    path = os.path.abspath(path)
    cmd = [python, "-m", "syntax_import"]
    if not color:
        cmd.append("--no-color")
    cmd += [path, *argv]
    env = dict(os.environ if base_env is None else base_env)
    parts = [os.path.normpath(os.path.abspath(p)) for p in extra_paths] + [package_root()]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if color:
        env.setdefault("FORCE_COLOR", "1")
    else:
        env.pop("FORCE_COLOR", None)
        env["NO_COLOR"] = "1"
        env["PYTHON_COLORS"] = "0"
    return cmd, env, os.path.dirname(path)


# --------------------------------------------------------------------------- output helpers
# ANSI escape sequences: CSI (ESC [ ... final byte), OSC (ESC ] ... BEL/ESC \), and simple ESC x
_ANSI_SEQ_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences (the Output pane shows plain text)."""
    return _ANSI_SEQ_RE.sub("", text)


class AnsiStripper:
    """Streaming version of :func:`strip_ansi`: an escape sequence split across chunks is held back
    until it is complete (or until  :meth:`flush`)."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, data: str) -> str:
        data = self._pending + data
        self._pending = ""
        cut = data.rfind("\x1b")
        if cut != -1:
            tail = data[cut:]
            if len(tail) < 64 and _ANSI_SEQ_RE.fullmatch(tail) is None and not any(c in tail for c in "\n\r"):
                # could be an unfinished escape sequence
                if re.fullmatch(r"\x1b(\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?)?", tail):
                    self._pending, data = tail, data[:cut]
        return strip_ansi(data)

    def flush(self) -> str:
        out, self._pending = self._pending, ""
        return strip_ansi(out)


_TB_RE = re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+)')


def parse_traceback_location(line: str) -> Optional[Tuple[str, int]]:
    """``('path', lineno)`` for a traceback line such as ``File "x.spy", line 3, in f``."""
    m = _TB_RE.search(line)
    if not m:
        return None
    return m.group("file"), int(m.group("line"))



# --------------------------------------------------------------------------- transformation errors
def _traceback_kwargs() -> Dict[str, Any]:
    # traceback formatting is never colorized here: the text is shown in a GUI pane. "colorize" only
    # exists on Python 3.13+ (where it defaults to False anyway); older versions must not get it.
    return {"colorize": False} if sys.version_info >= (3, 13) else {}


def _display_syntax_error(exc: SyntaxError) -> SyntaxError:
    """DirectiveError etc. are shown like a plain SyntaxError (same as the CLI)."""
    if type(exc) is SyntaxError or isinstance(exc, IndentationError):
        return exc
    plain = SyntaxError(exc.msg, (exc.filename, exc.lineno, exc.offset, exc.text))
    if hasattr(exc, "end_lineno"):
        plain.end_lineno, plain.end_offset = exc.end_lineno, exc.end_offset  # type: ignore[attr-defined]
    return plain


@dataclass
class StepError:
    """A failed transformation step."""

    step: str                      # "to python" or "AST"
    stage: str                     # "directive", "syntax module", "text_editor", "ast.parse" or "ast_editor"
    exception: BaseException
    text: str                      # plain text report (no ANSI escapes)
    filename: Optional[str] = None
    lineno: Optional[int] = None   # line in the source file, if known
    tp_lines: Tuple[int, ...] = ()      # step-2 error: lines of the to-python code (empty: unknown)
    source_lines: Tuple[int, ...] = ()  # the same, mapped to all corresponding lines of the source


def error_location(exc: BaseException, filename: str) -> Tuple[Optional[str], Optional[int]]:
    """(filename, lineno) of a SyntaxError that refers to the edited file, else (None, None)."""
    if isinstance(exc, SyntaxError) and exc.lineno and exc.filename in (None, filename, "<string>"):
        return exc.filename, exc.lineno
    return None, None


def format_transform_error(exc: BaseException, step: str, stage: str, filename: str = UNTITLED) -> str:
    """Plain-text report of a transformation error: step, stage, location, and the exception
    formatted like a traceback but **without** ANSI colors."""
    import traceback

    lines = ["Transformation error in step %s (%s)" % (step, stage)]
    if isinstance(exc, SyntaxError) and exc.lineno:
        lines.append("Location: %s, line %s" % (exc.filename or filename, exc.lineno))
    lines.append("")
    shown = _display_syntax_error(exc) if isinstance(exc, SyntaxError) else exc
    if isinstance(shown, SyntaxError):
        parts = traceback.format_exception(type(shown), shown, None, **_traceback_kwargs())
    else:
        parts = traceback.format_exception(type(shown), shown, _strip_idle_frames(shown.__traceback__),
                                           **_traceback_kwargs())
    text = "\n".join(lines) + "".join(parts)
    return strip_ansi(text).rstrip("\n") + "\n"


_IDLE_FILES = {os.path.normcase(os.path.abspath(__file__))}


def _strip_idle_frames(tb):
    """Drop leading traceback frames that belong to this module (the GUI's own call path)."""
    while tb is not None and os.path.normcase(os.path.abspath(tb.tb_frame.f_code.co_filename)) in _IDLE_FILES:
        tb = tb.tb_next
    return tb


def _stage_of(exc: BaseException, default: str) -> str:
    if isinstance(exc, core.DirectiveError):
        return "directive"
    if isinstance(exc, core.SyntaxModuleError):
        return "syntax module"
    return default


def _make_error(exc: BaseException, step: str, stage: str, filename: str) -> StepError:
    fn, ln = error_location(exc, filename)
    return StepError(step, stage, exc, format_transform_error(exc, step, stage, filename), fn, ln)


def step_to_python(source: Union[str, bytes], filename: str = UNTITLED,
                   extra_paths: Iterable[str] = ()
                   ) -> Tuple[Optional[ToPythonResult], Optional[StepError]]:
    """Step 1 for the GUI: (result, None) on success, (result or None, error) on failure.
    A failure of ast.parse on the produced code still returns the result (so it can be shown)."""
    try:
        res = run_text_stage(source, filename, extra_paths)
    except Exception as exc:  # noqa: BLE001
        return None, _make_error(exc, "to python", _stage_of(exc, "text_editor"), filename)
    if res.parse_error is not None:
        err = res.mapped_parse_error or res.parse_error
        return res, _make_error(err, "to python", "ast.parse", filename)
    return res, None


def step_ast(source: Union[str, bytes], filename: str = UNTITLED, extra_paths: Iterable[str] = (),
             include_attributes: bool = False) -> Tuple[Optional[AstComparison], Optional[StepError]]:
    """Step 2 for the GUI without a cache: runs step 1, then step 2 on its result.
    Returns (comparison, None) on success, (None, error) on failure; an error of step 1 keeps its
    step-1 label."""
    return step_ast_from(*step_to_python(source, filename, extra_paths), include_attributes=include_attributes,
                         extra_paths=extra_paths)


def _node_lines(node: Any) -> Optional[Tuple[int, int]]:
    ln = getattr(node, "lineno", None)
    if not isinstance(node, ast.AST) or not isinstance(ln, int) or ln < 1:
        return None
    end = getattr(node, "end_lineno", None)
    return ln, (end if isinstance(end, int) and end >= ln else ln)


def ast_error_location(exc: BaseException, tree: Optional[ast.AST]) -> Optional[Tuple[int, int]]:
    """Best-effort location (first line, last line) of a step-2 (ast_editor) error, in lines of the
    to-python code:

    1. a SyntaxError with a line number: its lineno .. end_lineno;
    2. otherwise the AST node the failing code was working on: in the deepest traceback frame that
       belongs to code outside this package, a local named node (the usual name in visitors), else
       any local that is an AST node with a line; frames are tried from the deepest one upwards;
    3. otherwise None (no lines are marked).
    """
    tp_loc = getattr(exc, "_tp_location", None)
    if tp_loc is not None:
        ln, end = tp_loc
        return ln, (end if isinstance(end, int) and end >= ln else ln)
    if isinstance(exc, SyntaxError) and exc.lineno:
        end = getattr(exc, "end_lineno", None)
        return exc.lineno, (end if isinstance(end, int) and end >= exc.lineno else exc.lineno)
    frames = []
    tb = exc.__traceback__
    while tb is not None:
        frames.append(tb.tb_frame)
        tb = tb.tb_next
    own = os.path.normcase(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for frame in reversed(frames):
        fname = os.path.normcase(os.path.abspath(frame.f_code.co_filename))
        if fname.startswith(own + os.sep):
            continue
        locs = frame.f_locals
        found = _node_lines(locs.get("node"))
        if found:
            return found
        for val in list(locs.values()):
            found = _node_lines(val)
            if found:
                return found
    return None


def source_lines_for(tp: ToPythonResult, first: int, last: int) -> Tuple[int, ...]:
    """All source lines that correspond to to-python lines first..last.

    A to-python line maps to one source line, but neighbouring source lines may have been joined
    into it (e.g. pipe continuation lines): the source lines of to-python line n are its mapped line
    up to (not including) the mapped line of the next mapped to-python line."""
    rows = dict(tp.mapping_rows())
    n_src = len(core._lines(tp.source))
    out: Set[int] = set()
    mapped = sorted((n, o) for n, o in rows.items() if o is not None)
    last_row = max(rows) if rows else 1
    for n in range(max(1, first), last + 1):
        o = rows.get(n)
        if o is None:
            o = tp.line_map.resolve(n)
        nxt = [oo for nn, oo in mapped if nn > n and oo > o]
        if nxt:
            stop = min(nxt) - 1
        elif n >= last_row:
            stop = n_src
        else:
            stop = o
        stop = max(stop, o)
        out.update(range(o, min(stop, n_src) + 1))
    return tuple(sorted(out))


def step_ast_from(res: Optional[ToPythonResult], err: Optional[StepError], include_attributes: bool = False,
                  extra_paths: Iterable[str] = ()
                  ) -> Tuple[Optional[AstComparison], Optional[StepError]]:
    """Step 2 on the outcome of step 1 (``(result, error)`` as returned by :func:`step_to_python`).

    A step-1 error is returned unchanged (still labeled step 1 / its real stage)."""
    if err is not None:
        return None, err
    assert res is not None
    try:
        return run_ast_stage(res, include_attributes=include_attributes, extra_paths=extra_paths), None
    except Exception as exc:  # noqa: BLE001
        err = _make_error(exc, "AST", "ast_editor", res.filename)
        loc = ast_error_location(exc, None)
        if loc is not None:
            n_tp = max(1, len(res.new_text.splitlines()))
            first = min(loc[0], n_tp)
            last = min(max(loc[1], first), n_tp)
            err.tp_lines = tuple(range(first, last + 1))
            err.source_lines = source_lines_for(res, first, last)
        return None, err


# --------------------------------------------------------------------------- step-1 cache
class Step1Cache:
    """Caches the outcome of step 1 so that step 2 does not rerun it unless its inputs changed.

    The key is: source text, filename, the extra sys.path folders (in order) and the file's folder.
    Both successful results and step-1 errors are cached. Step 2 works on copies, so the cached
    result is never modified. In the editor this cache lives in the worker process; a changed
    syntax module is picked up because the editor replaces the worker (Clear cache, a change of
    the edited file's code, or of the sys.path folders)."""

    def __init__(self) -> None:
        self.runs = 0                  # number of times step 1 was actually executed
        self.hits = 0
        self.invalidate()

    def invalidate(self) -> None:
        self._key: Optional[Tuple[Any, ...]] = None
        self._value: Optional[Tuple[Optional[ToPythonResult], Optional[StepError]]] = None

    @staticmethod
    def _make_key(source: str, filename: str, extra_paths: Sequence[str]) -> Tuple[Any, ...]:
        return (source, filename, tuple(_key(p) for p in extra_paths), _script_dir(filename))

    def get(self, source: Union[str, bytes], filename: str = UNTITLED,
            extra_paths: Iterable[str] = ()) -> Tuple[Optional[ToPythonResult], Optional[StepError]]:
        """Return step 1's (result, error) for these inputs, computing it only if needed."""
        source = core._decode(source)
        extra = list(extra_paths)
        key = self._make_key(source, filename, extra)
        if self._value is not None and key == self._key:
            self.hits += 1
            return self._value
        self._value = step_to_python(source, filename, extra)
        self._key = key
        self.runs += 1
        return self._value
