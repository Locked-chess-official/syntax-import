"""Core pipeline: parse the ``syntax import`` directive, call the syntax module, remap line
numbers, compile and execute.

Pipeline::

    source --validate/blank the directive line--> text
           --text_editor(text, text, context)--> (new_text, line_map)
           --ast.parse(new_text)--> tree
           --ast_editor(tree, line_map, context)--> tree'
           --rewrite node line numbers back to the original file via line_map--> compile --> exec

The ``context`` dict handed to the editors is normalized: everything syntax_import itself creates
lives under ``context["__all__"]``; every other module stores its own data under
``context[__name__]`` (its own module name). ``context["__all__"]["__inject__"]`` is a dict that is
injected into the finally executed module as the variable ``__syntax_import_variables__``; by
convention each module writes into it under its own name::

    context["__all__"]["__inject__"].setdefault(__name__, {})["key"] = value
"""

import ast
import builtins
import contextlib
import contextvars
import importlib
import importlib.util
import inspect
import io
import linecache
import os
import re
import sys
import tokenize
import types
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, Union

from .linemap import LineMap

__all__ = [
    "Directive",
    "DirectiveError",
    "SyntaxModuleError",
    "TransformResult",
    "CurrentSource",
    "PUBLIC_KEY",
    "INJECT_KEY",
    "INJECT_VARIABLE",
    "new_context",
    "public_context",
    "inject_dict",
    "inject_variables",
    "parse_directive",
    "load_syntax_module",
    "check_syntax_module",
    "call_text_editor",
    "call_ast_editor",
    "remap_syntax_error",
    "remap_tree",
    "transform",
    "compile_source",
    "exec_transformed",
    "run_source",
    "run_file",
    "get_current_source",
    "modified_filename",
]

PUBLIC_KEY = "__all__"                           # context key holding data created by syntax_import itself
INJECT_KEY = "__inject__"                        # key (inside context["__all__"]) of the dict to inject
INJECT_VARIABLE = "__syntax_import_variables__"  # variable in the executed module that receives that dict

_SHOW_ORIGINAL = "original"
_SHOW_MODIFIED = "modified"


class DirectiveError(SyntaxError):
    """The ``syntax import`` directive is misplaced or malformed (a subclass of SyntaxError)."""


class SyntaxModuleError(ImportError):
    """The syntax module cannot be imported, or does not export ``text_editor`` / ``ast_editor``."""


def public_context(context: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``context["__all__"]`` (the data syntax_import itself created), creating it if missing."""
    return context.setdefault(PUBLIC_KEY, {})


def inject_dict(context: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``context["__all__"]["__inject__"]``: the dict injected into the executed module as
    ``__syntax_import_variables__`` (created if missing)."""
    return public_context(context).setdefault(INJECT_KEY, {})


def new_context() -> Dict[str, Any]:
    """A fresh top-level context: ``{"__all__": {"__inject__": {}}}``."""
    return {PUBLIC_KEY: {INJECT_KEY: {}}}


@dataclass
class Directive:
    """The ``syntax import package.module`` directive at the top of a file."""

    module_name: str
    lineno: int       # first line of the directive (1-based)
    end_lineno: int   # last line of the directive (> lineno when a backslash continuation is used)


@dataclass
class CurrentSource:
    """The file currently being transformed (editors can read it via :func:`get_current_source`)."""

    filename: str
    module_name: str


@dataclass
class TransformResult:
    """Result of :func:`transform`."""

    filename: str                 # real file name
    display_filename: str         # file name used by the code object / tracebacks
    source: str                   # original source (including the directive line)
    text: str                     # source with the directive line blanked, as passed to text_editor
    new_text: str                 # output of text_editor (equals source when there is no directive)
    line_map: LineMap             # new_text line -> original file line
    tree: ast.Module              # final AST (line numbers remapped to the file in "original" mode)
    code: types.CodeType
    directive: Optional[Directive]
    syntax_module: Optional[types.ModuleType]
    show: str
    context: Dict[str, Any] = field(default_factory=new_context)   # the context the editors received


_current: "contextvars.ContextVar[Optional[CurrentSource]]" = contextvars.ContextVar(
    "syntax_import_current", default=None
)


def get_current_source() -> Optional[CurrentSource]:
    """Inside a text_editor / ast_editor, return the current file and syntax module name; otherwise None."""
    return _current.get()


# --------------------------------------------------------------------------- helpers
def _lines(text: str) -> List[str]:
    """Split lines the same way tokenize does (only on ``\\n``, keeping line endings)."""
    return io.StringIO(text).readlines()


def _line_at(lines: List[str], lineno: Optional[int]) -> Optional[str]:
    if lineno is None or lineno < 1 or lineno > len(lines):
        return None
    return lines[lineno - 1].rstrip("\r\n")


def _is_real_file(filename: str) -> bool:
    try:
        return os.path.isfile(filename)
    except (TypeError, ValueError):
        return False


def _register_linecache(filename: str, text: str) -> None:
    """Register text in linecache so tracebacks can show it (mtime=None survives checkcache)."""
    lines = _lines(text)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    linecache.cache[filename] = (len(text), None, lines, filename)


def modified_filename(filename: str, module_name: str) -> str:
    """Pseudo file name used for the modified code when ``show='modified'``."""
    return "%s <syntax import %s>" % (filename, module_name)


def _decode(source: Union[str, bytes]) -> str:
    if isinstance(source, bytes):
        return importlib.util.decode_source(source)
    return source


# --------------------------------------------------------------------------- directive parsing
_DIRECTIVE_RE = re.compile(r"^([ \t]*)syntax[ \t]+import\b[ \t]*(.*?)[ \t]*(?:#.*)?$")
_DOTTED_RE = re.compile(r"^[A-Za-z_]\w*(?:[ \t]*\.[ \t]*[A-Za-z_]\w*)*$")

_SKIP_TOKENS = {tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING}


def _iter_logical_lines(text: str) -> Iterator[List[tokenize.TokenInfo]]:
    """Yield the significant tokens of each logical line (skipping comments, blank lines, indents)."""
    toks: List[tokenize.TokenInfo] = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type in _SKIP_TOKENS:
            continue
        if tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
            if toks:
                yield toks
                toks = []
            continue
        toks.append(tok)
    if toks:
        yield toks


def _is_directive_tokens(toks: List[tokenize.TokenInfo]) -> bool:
    return (
        len(toks) >= 2
        and toks[0].type == tokenize.NAME
        and toks[0].string == "syntax"
        and toks[1].type == tokenize.NAME
        and toks[1].string == "import"
    )


def _dup_message(found: "Directive") -> str:
    return (
        "only one 'syntax import' is allowed per file (line %d already declares %r); "
        "to combine several syntaxes, write a composite syntax module that delegates to them"
        % (found.lineno, found.module_name)
    )


def parse_directive(source: str, filename: str = "<string>") -> Tuple[Optional[Directive], str]:
    """Parse and validate the ``syntax import`` directive.

    Rules:

    * the form is ``syntax import package.module`` (a trailing comment is allowed); exactly one module;
    * it must be the first statement: only blank lines, comments (including shebang / encoding
      cookie) and at most one module docstring may precede it;
    * it must come before any ``from __future__ import``;
    * at most one per file; anywhere else it raises :class:`DirectiveError` (a ``SyntaxError``
      with the correct file name and line number).

    Returns ``(directive or None, text)`` where ``text`` is the source with the directive line(s)
    **replaced by empty lines** (the line count is unchanged, so line numbers in ``text`` equal
    line numbers in the original file).
    """
    lines = _lines(source)
    found: Optional[Directive] = None
    seen_code = False
    seen_doc = False
    future_line: Optional[int] = None
    last_end = 0

    def err(msg: str, lineno: int, col: int) -> SyntaxError:
        return DirectiveError(msg, (filename, lineno, col + 1, _line_at(lines, lineno)))

    def accept(name_parts: str, lineno: int, end_lineno: int, col: int) -> None:
        nonlocal found
        if found is not None:
            raise err(_dup_message(found), lineno, col)
        if future_line is not None:
            raise err(
                "'syntax import' must come before any 'from __future__' import (found on line %d)" % future_line,
                lineno, col,
            )
        if seen_code or col > 0:
            raise err(
                "'syntax import' must be at the top of the file: only comments, blank lines or a module "
                "docstring may precede it, and it must not be indented",
                lineno, col,
            )
        name_parts = name_parts.strip()
        if "," in name_parts:
            raise err(
                "'syntax import' accepts exactly one syntax module; to combine several syntaxes, "
                "write a composite syntax module that delegates to them",
                lineno, col,
            )
        if not _DOTTED_RE.match(name_parts):
            raise err("invalid 'syntax import' statement, expected: syntax import package.module", lineno, col)
        found = Directive(re.sub(r"\s+", "", name_parts), lineno, end_lineno)

    try:
        for toks in _iter_logical_lines(source):
            first = toks[0]
            lineno, col = first.start
            end_lineno = toks[-1].end[0]
            if _is_directive_tokens(toks):
                # rebuild the module name from the tokens and let accept() validate it
                name = " ".join(t.string for t in toks[2:]) or "?"
                accept(name, lineno, end_lineno, col)
            elif (
                not seen_code and not seen_doc and found is None
                and all(t.type == tokenize.STRING for t in toks)
            ):
                seen_doc = True
            else:
                if (
                    len(toks) >= 2 and first.string == "from"
                    and toks[1].string == "__future__"
                    and future_line is None
                ):
                    future_line = lineno
                seen_code = True
            last_end = end_lineno
    except DirectiveError:
        raise
    except (tokenize.TokenError, SyntaxError):
        # the custom syntax broke tokenize: fall back to a line-by-line regex scan for the rest
        seen_code = True
        for i in range(last_end, len(lines)):
            m = _DIRECTIVE_RE.match(lines[i].rstrip("\r\n"))
            if m:
                accept(m.group(2) or "?", i + 1, i + 1, len(m.group(1)))

    if found is None:
        return None, source

    new_lines = list(lines)
    for i in range(found.lineno - 1, found.end_lineno):
        line = new_lines[i]
        new_lines[i] = line[len(line.rstrip("\r\n")):]  # keep only the line ending
    return found, "".join(new_lines)


# --------------------------------------------------------------------------- syntax modules
def load_syntax_module(name: str, filename: Optional[str] = None, lineno: Optional[int] = None) -> types.ModuleType:
    """Import a syntax module like any other module and check that it exports callable
    ``text_editor`` and ``ast_editor``. Works for pure Python and C extension modules alike."""
    where = "" if filename is None else " (%s:%s)" % (filename, lineno)
    try:
        mod = importlib.import_module(name)
    except ImportError as exc:
        raise SyntaxModuleError("cannot import syntax module %r%s: %s" % (name, where, exc), name=name) from exc
    check_syntax_module(mod, name, where)
    return mod


def check_syntax_module(mod: Any, name: Optional[str] = None, where: str = "") -> None:
    """Raise :class:`SyntaxModuleError` unless ``mod`` exports callable text_editor and ast_editor."""
    name = name or getattr(mod, "__name__", repr(mod))
    missing = [attr for attr in ("text_editor", "ast_editor") if not callable(getattr(mod, attr, None))]
    if missing:
        raise SyntaxModuleError(
            "module %r%s cannot be used with 'syntax import': it must export callable text_editor "
            "and ast_editor; missing: %s" % (name, where, ", ".join(missing)),
            name=name,
        )


def _fix_editor_syntax_error(exc: SyntaxError, filename: str, lines: List[str]) -> None:
    if not exc.filename or exc.filename in ("<unknown>", "<string>"):
        exc.filename = filename
    if exc.lineno and not exc.text:
        exc.text = _line_at(lines, exc.lineno)


def call_text_editor(mod: Any, text: str, original_text: str, context: Dict[str, Any],
                     filename: Optional[str] = None) -> Tuple[str, LineMap]:
    """Call ``mod.text_editor``, validate its result and normalize the line map to :class:`LineMap`.

    Line numbers in a ``SyntaxError`` raised by the editor refer to the ``text`` it received.
    """
    name = getattr(mod, "__name__", repr(mod))
    try:
        result = mod.text_editor(text, original_text, context)
    except SyntaxError as exc:
        if filename is not None:
            _fix_editor_syntax_error(exc, filename, _lines(text))
        raise
    if not (isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str)):
        raise TypeError(
            "%s.text_editor must return a (new_text: str, line_map) tuple, got %r" % (name, type(result).__name__)
        )
    try:
        line_map = LineMap.coerce(result[1])
    except TypeError as exc:
        raise TypeError("%s.text_editor returned an invalid line_map: %s" % (name, exc)) from None
    return result[0], line_map


def _ast_editor_arity(fn: Callable) -> Optional[int]:
    """3 if ``fn`` accepts (tree, line_map, context), 2 if only (tree, line_map), None if unknown.

    Signatures of C functions are often unavailable (no ``__text_signature__``), hence ``None``.
    """
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return None
    try:
        sig.bind(None, None, None)
        return 3
    except TypeError:
        return 2


# argument-count errors as produced by CPython for Python and C callables, e.g.
#   "f() takes 2 positional arguments but 3 were given"
#   "function takes exactly 2 arguments (3 given)"            (PyArg_ParseTuple)
#   "ast_editor expected 2 arguments, got 3"                  (METH_FASTCALL / _PyArg_CheckPositional)
_ARITY_ERROR_RE = re.compile(
    r"takes (?:exactly |at most |at least )?\d+ (?:positional )?arguments? \(\d+ given\)"
    r"|takes (?:from \d+ to )?\d+ positional arguments? but \d+ (?:were|was) given"
    r"|expected (?:at most |exactly )?\d+ arguments?, got \d+"
)


def call_ast_editor(mod: Any, tree: ast.Module, line_map: LineMap, context: Dict[str, Any]) -> ast.Module:
    """Call ``mod.ast_editor(tree, line_map, context)`` (``context`` is omitted when the editor
    only accepts two arguments).

    Returning ``None`` means ``tree`` was modified in place. For callables without an inspectable
    signature (e.g. C extension functions) three arguments are tried first, falling back to two
    if the call fails with an argument-count ``TypeError``.
    """
    name = getattr(mod, "__name__", repr(mod))
    fn = mod.ast_editor
    arity = _ast_editor_arity(fn)
    if arity == 3:
        result = fn(tree, line_map, context)
    elif arity == 2:
        result = fn(tree, line_map)
    else:
        try:
            result = fn(tree, line_map, context)
        except TypeError as exc:
            if not _ARITY_ERROR_RE.search(str(exc)):
                raise
            result = fn(tree, line_map)
    if result is None:
        result = tree
    if not isinstance(result, ast.Module):
        raise TypeError("%s.ast_editor must return an ast.Module (or None for in-place edits), got %r"
                        % (name, type(result).__name__))
    return result


# --------------------------------------------------------------------------- line remapping
def _indent_bytes(line: Optional[str]) -> int:
    if not line:
        return 0
    return len((line[: len(line) - len(line.lstrip())]).encode("utf-8"))


def _len_bytes(line: Optional[str]) -> int:
    return len((line or "").encode("utf-8"))


def remap_syntax_error(exc: SyntaxError, line_map: LineMap, new_lines: List[str], old_lines: List[str],
                       filename: Optional[str] = None, note: Optional[str] = None) -> SyntaxError:
    """Convert a SyntaxError located in the "new" code into a new SyntaxError located in the "old" code."""
    filename = filename or exc.filename
    if not exc.lineno:
        return SyntaxError(exc.msg, (filename, exc.lineno, exc.offset, exc.text))
    new_ln = exc.lineno
    old_ln = line_map.resolve(new_ln)
    new_text = _line_at(new_lines, new_ln)
    old_text = _line_at(old_lines, old_ln)
    same = line_map.get(new_ln) == old_ln and new_text == old_text
    msg = exc.msg
    if same:
        offset = exc.offset
        end_off = getattr(exc, "end_offset", None)
        end_ln = getattr(exc, "end_lineno", None)
        end_ln = line_map.resolve(end_ln) if end_ln else None
        if end_ln is not None and end_ln != old_ln:
            end_ln, end_off = None, None
    else:
        stripped = old_text or ""
        offset = len(stripped) - len(stripped.lstrip()) + 1
        end_ln, end_off = old_ln, len(stripped) + 1
        if note is None and new_text is not None:
            note = "transformed code line %d: %s" % (new_ln, new_text.strip())
    if note:
        msg = "%s (%s)" % (msg, note)
    new = SyntaxError(msg, (filename, old_ln, offset, old_text))
    if hasattr(new, "end_lineno"):
        new.end_lineno = end_ln
        new.end_offset = end_off
    return new


def remap_tree(tree: ast.AST, line_map: LineMap, new_lines: List[str], old_lines: List[str]) -> ast.AST:
    """Rewrite every node position from "new" line numbers to "old" line numbers (in place).

    Column offsets are kept when a line is unchanged by the transformation; otherwise they are
    widened to cover the whole original line so traceback carets never point at the wrong place.
    """
    for node in ast.walk(tree):
        if "lineno" not in getattr(node, "_attributes", ()):
            continue
        ln = getattr(node, "lineno", None)
        if ln is None:
            continue
        old_ln = line_map.resolve(ln)
        eln = getattr(node, "end_lineno", None) or ln
        old_eln = line_map.resolve(eln)
        if old_eln < old_ln:
            old_eln = old_ln
        start_same = line_map.get(ln) == old_ln and _line_at(new_lines, ln) == _line_at(old_lines, old_ln)
        end_same = line_map.get(eln) == old_eln and _line_at(new_lines, eln) == _line_at(old_lines, old_eln)
        node.lineno = old_ln # type: ignore
        if not start_same:
            node.col_offset = _indent_bytes(_line_at(old_lines, old_ln)) # type: ignore
        if hasattr(node, "end_lineno"):
            node.end_lineno = old_eln # type: ignore
            if not end_same or getattr(node, "end_col_offset", None) is None:
                node.end_col_offset = max(_len_bytes(_line_at(old_lines, old_eln)), 0) # type: ignore
            if old_ln == old_eln and node.end_col_offset is not None and node.end_col_offset < node.col_offset: # type: ignore
                node.end_col_offset = max(node.col_offset, _len_bytes(_line_at(old_lines, old_eln))) # type: ignore
    return tree


# --------------------------------------------------------------------------- main pipeline
def transform(source: Union[str, bytes], filename: str = "<string>", *, show: str = _SHOW_ORIGINAL) -> TransformResult:
    """Run the whole transformation pipeline and return a :class:`TransformResult` (with a code object).

    ``show``:

    * ``"original"`` (default): AST line numbers are mapped back to the original file, so tracebacks
      show the code of the real file;
    * ``"modified"``: line numbers of the modified code are kept and the modified code is registered
      in linecache under the pseudo file name ``"<file> <syntax import module>"``, so tracebacks
      show the modified code.
    """
    if show not in (_SHOW_ORIGINAL, _SHOW_MODIFIED):
        raise ValueError("show must be 'original' or 'modified'")
    source = _decode(source)
    if not _is_real_file(filename):
        _register_linecache(filename, source)
    directive, text = parse_directive(source, filename)
    src_lines = _lines(source)
    context = new_context()

    if directive is None:
        tree = ast.parse(source, filename)
        code = compile(tree, filename, "exec", dont_inherit=True)
        return TransformResult(filename, filename, source, source, source, LineMap.identity(),
                               tree, code, None, None, show, context)

    mod = load_syntax_module(directive.module_name, filename, directive.lineno)
    token = _current.set(CurrentSource(filename, directive.module_name))
    try:
        new_text, line_map = call_text_editor(mod, text, text, context, filename)
        new_lines = _lines(new_text)
        if show == _SHOW_ORIGINAL:
            display = filename
        else:
            display = modified_filename(filename, directive.module_name)
            _register_linecache(display, new_text)

        try:
            tree = ast.parse(new_text, display)
        except SyntaxError as exc:
            if show == _SHOW_ORIGINAL:
                raise remap_syntax_error(exc, line_map, new_lines, src_lines, filename) from None
            raise

        try:
            tree = call_ast_editor(mod, tree, line_map, context)
        except SyntaxError as exc:
            if show == _SHOW_ORIGINAL and exc.lineno:
                raise remap_syntax_error(exc, line_map, new_lines, src_lines, filename) from None
            _fix_editor_syntax_error(exc, display, new_lines)
            raise
        ast.fix_missing_locations(tree)
        if show == _SHOW_ORIGINAL:
            remap_tree(tree, line_map, new_lines, src_lines)
    finally:
        _current.reset(token)

    try:
        code = compile(tree, display, "exec", dont_inherit=True)
    except SyntaxError as exc:
        if exc.lineno and not exc.text:
            exc.text = _line_at(src_lines if show == _SHOW_ORIGINAL else new_lines, exc.lineno)
        raise
    return TransformResult(filename, display, source, text, new_text, line_map, tree, code,
                           directive, mod, show, context)


def compile_source(source: Union[str, bytes], filename: str = "<string>", *, show: str = _SHOW_ORIGINAL) -> types.CodeType:
    """Transform and compile; return only the code object."""
    return transform(source, filename, show=show).code


def inject_variables(namespace: Dict[str, Any], result: "TransformResult") -> None:
    """Inject ``result.context["__all__"]["__inject__"]`` into a module namespace as
    ``__syntax_import_variables__`` (the very same dict object). Files without a ``syntax import``
    directive are plain Python and get nothing injected."""
    if result.directive is not None:
        namespace[INJECT_VARIABLE] = inject_dict(result.context)


@contextlib.contextmanager
def _swap_main(module: types.ModuleType, argv: Optional[List[str]]) -> Iterator[None]:
    saved_main = sys.modules.get("__main__")
    saved_argv = sys.argv
    sys.modules["__main__"] = module
    if argv is not None:
        sys.argv = list(argv)
    try:
        yield
    finally:
        if saved_main is not None:
            sys.modules["__main__"] = saved_main
        sys.argv = saved_argv


def exec_transformed(result: TransformResult, *, module_name: str = "__main__",
                     init_globals: Optional[Dict[str, Any]] = None,
                     argv: Optional[List[str]] = None) -> Dict[str, Any]:
    """Execute a transformation result in a brand-new module namespace and return that namespace.

    When ``module_name == "__main__"``, ``sys.modules['__main__']`` is temporarily replaced by the
    new module while it runs. If the file had a ``syntax import`` directive, the dict
    ``context["__all__"]["__inject__"]`` is available in it as ``__syntax_import_variables__``.
    """
    module = types.ModuleType(module_name)
    ns = module.__dict__
    ns.update(__builtins__=builtins, __file__=result.filename, __loader__=None,
              __spec__=None, __cached__=None, __package__=None)
    if init_globals:
        ns.update(init_globals)
    inject_variables(ns, result)
    if module_name == "__main__":
        with _swap_main(module, argv):
            exec(result.code, ns)
    else:
        exec(result.code, ns)
    return ns


def run_source(source: Union[str, bytes], filename: str = "<string>", *, show: str = _SHOW_ORIGINAL,
               module_name: str = "__main__", init_globals: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Transform and execute a piece of source code; return the module namespace."""
    return exec_transformed(transform(source, filename, show=show), module_name=module_name,
                            init_globals=init_globals)


def run_file(path: str, *, show: str = _SHOW_ORIGINAL, module_name: str = "__main__",
             argv: Optional[List[str]] = None, init_globals: Optional[Dict[str, Any]] = None,
             prepare: bool = False) -> Dict[str, Any]:
    """Read and execute a file (with or without a ``syntax import``); return the module namespace.

    When ``argv`` is not None, ``sys.argv`` is temporarily replaced by it. With ``prepare=True`` the
    file's startup config (``<name>_syntax_prepare.json``, see :mod:`syntax_import.prepare`) is
    applied first: its ``paths`` go to the front of ``sys.path`` (they stay there) and its ``run``
    entries are called; errors raise :class:`syntax_import.prepare.PrepareError`.
    """
    with open(path, "rb") as f:
        data = f.read()
    if prepare:
        from . import prepare as _prepare
        _prepare.apply(path)
    result = transform(data, path, show=show)
    return exec_transformed(result, module_name=module_name, init_globals=init_globals, argv=argv)
