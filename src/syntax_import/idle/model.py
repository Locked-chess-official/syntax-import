"""Tk-independent logic of :mod:`syntax_import.idle`.

Everything here can be used (and is unit-tested) without a display:

* :class:`SysPathEntries` / :func:`import_environment` -- extra ``sys.path`` folders that apply to the
  transform / AST steps (in this process) and to the run step (via ``PYTHONPATH``);
* :func:`run_text_stage` -- step 1, "to python": the code produced by the syntax module's ``text_editor``;
* :func:`run_ast_stage` -- step 2: ``ast.parse`` of that code next to the tree returned by ``ast_editor``;
* :func:`build_run_command` / :func:`split_args` -- step 3: run the file in a subprocess with ``sys.argv``;
* :func:`collect_colorize_patterns` / :func:`build_colorizer_prog` -- ``colorize_pattern`` support;
* :class:`AnsiParser`, :func:`parse_traceback_location` -- helpers for the output pane.
"""

import ast
import contextlib
import difflib
import importlib
import os
import re
import shlex
import sys
import types
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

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
    "SysPathEntries", "import_environment", "ToPythonResult", "AstComparison", "run_text_stage",
    "run_ast_stage", "dump_tree", "diff_marks", "ColorizeSpec", "DIRECTIVE_PATTERN",
    "collect_colorize_patterns", "build_colorizer_prog", "syntax_modules_for_coloring",
    "split_args", "package_root", "build_run_command", "AnsiParser", "parse_traceback_location",
]

UNTITLED = "<untitled>"


# --------------------------------------------------------------------------- sys.path
def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


class SysPathEntries:
    """Ordered, de-duplicated list of extra ``sys.path`` folders.

    The GUI only adds entries chosen with a folder dialog; this class additionally insists that
    every entry is an existing directory.
    """

    def __init__(self, entries: Iterable[str] = ()):
        self._entries: List[str] = []
        for e in entries:
            self.add(e)

    def add(self, path: str) -> bool:
        """Add a folder (made absolute); return False if it is already present."""
        if not path or not os.path.isdir(path):
            raise ValueError("not an existing folder: %r" % (path,))
        norm = os.path.normpath(os.path.abspath(path))
        if any(_key(e) == _key(norm) for e in self._entries):
            return False
        self._entries.append(norm)
        return True

    def remove(self, path: str) -> None:
        self._entries = [e for e in self._entries if _key(e) != _key(path)]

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


def _under(path: Optional[str], roots: Sequence[str]) -> bool:
    if not path:
        return False
    p = _key(path)
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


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
        roots = [_key(p) for p in front]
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


def run_ast_stage(source: Union[str, bytes], filename: str = UNTITLED, extra_paths: Iterable[str] = (),
                  include_attributes: bool = False) -> AstComparison:
    """Step 2: re-run step 1, then compare ``ast.parse(new_text)`` with the tree produced by the
    syntax module's ``ast_editor`` (called with the context of the text stage, like
    :func:`syntax_import.transform`). Positions of both trees refer to the "to python" code."""
    source = core._decode(source)
    with import_environment(extra_paths, _script_dir(filename)):
        tp = _text_stage(source, filename)
        if tp.parse_error is not None:
            raise tp.mapped_parse_error or tp.parse_error
        before = ast.parse(tp.new_text, "<to python>")
        after = ast.parse(tp.new_text, "<to python>")
        if tp.module is not None:
            token = core._current.set(CurrentSource(filename, tp.module_name or "?"))
            try:
                after = call_ast_editor(tp.module, after, tp.line_map, tp.context)
            except SyntaxError as exc:
                if exc.lineno:
                    raise remap_syntax_error(exc, tp.line_map, core._lines(tp.new_text),
                                             core._lines(source), filename) from None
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
    return colorizer.prog, dict(colorizer.prog_group_name_to_tag)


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
    combined = re.compile("|".join(spec.patterns + [prog.pattern]), prog.flags)
    group_to_tag.update(spec.tags)
    return combined, group_to_tag


def syntax_modules_for_coloring(source: str, filename: str = UNTITLED,
                                extra_paths: Iterable[str] = ()) -> Tuple[Optional[str], List[Any], Optional[str]]:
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
                      python: Optional[str] = None, color: bool = True,
                      base_env: Optional[Dict[str, str]] = None) -> Tuple[List[str], Dict[str, str], str]:
    """Return ``(cmd, env, cwd)`` to run ``path`` with ``python -m syntax_import``.

    ``sys.argv`` of the program is ``[path, *argv]``; ``PYTHONPATH`` gets ``extra_paths`` (after
    the script folder, which the CLI inserts itself) followed by the folder of this very
    ``syntax_import`` package, so the subprocess uses the same version as the GUI."""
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
    return cmd, env, os.path.dirname(path)


# --------------------------------------------------------------------------- output helpers
_ANSI_RE = re.compile(r"\x1b\[([0-9;]*)([A-Za-z])")
_COLORS = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]


class AnsiParser:
    """Incrementally split text containing ANSI SGR escapes into ``(text, tags)`` segments.

    Tags are ``"ansi_bold"``, ``"ansi_<color>"`` and ``"ansi_bright_<color>"``; other escape
    sequences are dropped. An incomplete escape at the end of a chunk is kept for the next one."""

    def __init__(self) -> None:
        self.bold = False
        self.fg: Optional[str] = None
        self._pending = ""

    def _tags(self) -> Tuple[str, ...]:
        tags = []
        if self.bold:
            tags.append("ansi_bold")
        if self.fg:
            tags.append(self.fg)
        return tuple(tags)

    def _apply(self, params: str) -> None:
        codes = [int(c) if c.isdigit() else 0 for c in params.split(";")] if params else [0]
        for c in codes:
            if c == 0:
                self.bold, self.fg = False, None
            elif c == 1:
                self.bold = True
            elif c == 22:
                self.bold = False
            elif 30 <= c <= 37:
                self.fg = "ansi_" + _COLORS[c - 30]
            elif 90 <= c <= 97:
                self.fg = "ansi_bright_" + _COLORS[c - 90]
            elif c == 39:
                self.fg = None

    def feed(self, data: str) -> List[Tuple[str, Tuple[str, ...]]]:
        data = self._pending + data
        self._pending = ""
        cut = data.rfind("\x1b")
        if cut != -1 and not _ANSI_RE.match(data, cut):
            tail = data[cut:]
            if len(tail) < 32 and re.fullmatch(r"\x1b(\[[0-9;]*)?", tail):
                self._pending, data = tail, data[:cut]
        out: List[Tuple[str, Tuple[str, ...]]] = []
        pos = 0
        for m in _ANSI_RE.finditer(data):
            if m.start() > pos:
                out.append((data[pos:m.start()], self._tags()))
            if m.group(2) == "m":
                self._apply(m.group(1))
            pos = m.end()
        if pos < len(data):
            out.append((data[pos:], self._tags()))
        return out


_TB_RE = re.compile(r'File "(?P<file>[^"]+)", line (?P<line>\d+)')


def parse_traceback_location(line: str) -> Optional[Tuple[str, int]]:
    """``('path', lineno)`` for a traceback line such as ``File "x.spy", line 3, in f``."""
    m = _TB_RE.search(line)
    if not m:
        return None
    return m.group("file"), int(m.group("line"))
