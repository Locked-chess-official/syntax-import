"""Example syntax module (text level + AST level): the pipe operator ``|>``

    value |> func            ->  func(value)
    value |> func(a, _, b)   ->  func(a, value, b)     # ``_`` is a placeholder (first one only)
    a |> f |> g              ->  g(f(a))

Continuation lines starting with ``|>`` are supported as well (no parentheses needed)::

    result = data
        |> sorted
        |> list

How it works:

1. text_editor: rewrites ``|>`` into ``| <marker> |`` (so that Python can parse it) and joins
   continuation lines starting with ``|>`` onto the previous line -- **the line count shrinks**,
   so a non-identity line_map is returned; the marker name is stored in
   ``context[__name__]["marker"]`` for the ast_editor (every module keeps its private data under its own
   module name; public data goes into ``context["__all__"]``, see below);
2. ast_editor: rewrites BinOps shaped like ``(X | marker) | F`` into function calls.

The pipe statistics are also injected into the executed module (through ``context["__all__"]["__inject__"]``): afterwards
``__syntax_import_variables__[__name__]["stats"]`` is ``{"pipes": <count>, "joined_lines": <count>}``
(``__name__`` being this module's name, e.g. ``"syntax_import.examples.pipe"``).
"""

import ast
import io
import tokenize

DEFAULT_MARKER = "__pipe__"
PLACEHOLDER = "_"


def _choose_marker(text):
    marker, n = DEFAULT_MARKER, 0
    while marker in text:
        n += 1
        marker = "__pipe%d__" % n
    return marker


def _indent(line):
    return line[: len(line) - len(line.lstrip(" \t"))]


def text_editor(text, original_text, context):
    marker = _choose_marker(text)
    mine = context.setdefault(__name__, {})   # this module's private part of the context
    mine["marker"] = marker
    replacement = "| %s |" % marker
    orig_lines = io.StringIO(text).readlines()

    # Continuation lines starting with ``|>`` make tokenize fail with indentation errors, so first
    # give these "candidate" lines the indentation of the previous non-blank line, then tokenize
    # (for analysis only; candidates that turn out to be inside a string are restored).
    lines = list(orig_lines)
    candidates = set()
    prev_indent = ""
    for i, line in enumerate(lines):
        stripped = line.lstrip(" \t")
        if stripped.startswith("|>"):
            candidates.add(i + 1)
            lines[i] = prev_indent + stripped
        elif stripped.strip():
            prev_indent = _indent(line)
    toks = list(tokenize.generate_tokens(io.StringIO("".join(lines)).readline))

    edits = {}         # line -> [column of the ``|`` of each ``|>``, ...]
    leading = set()    # lines that really are ``|>`` continuation lines
    for a, b in zip(toks, toks[1:]):
        if (a.type == tokenize.OP and a.string == "|" and b.type == tokenize.OP
                and b.string.startswith(">") and b.start == (a.start[0], a.start[1] + 1)):
            row, col = a.start
            if b.string != ">":
                raise SyntaxError("invalid use of |>", (None, row, col + 1, orig_lines[row - 1].rstrip("\n")))
            edits.setdefault(row, []).append(col)
            if not lines[row - 1][:col].strip():
                leading.add(row)
    for row in candidates - leading:
        if row not in edits:
            lines[row - 1] = orig_lines[row - 1]   # inside a string: keep unchanged

    comments = {}      # line -> start column of its comment (shifted by the replacements)
    for t in toks:
        if t.type == tokenize.COMMENT:
            row, col = t.start
            shift = sum(len(replacement) - 2 for c in edits.get(row, ()) if c < col)
            comments[row] = col + shift

    stats = mine.setdefault("stats", {"pipes": 0, "joined_lines": 0})
    # expose the statistics to the executed module (__syntax_import_variables__[__name__]["stats"])
    context.setdefault("__all__", {}).setdefault("__inject__", {}).setdefault(__name__, {})["stats"] = stats
    for row, cols in edits.items():
        line = lines[row - 1]
        for col in sorted(cols, reverse=True):
            line = line[:col] + replacement + line[col + 2:]
            stats["pipes"] += 1
        lines[row - 1] = line

    def code_part(row):
        line = lines[row - 1].rstrip("\r\n")
        if row in comments:
            line = line[: comments[row]]
        return line.rstrip()

    out = []          # lines of the new code
    line_map = {}     # new line -> old line
    joined = set()    # new lines whose comment was already stripped
    for row, line in enumerate(lines, 1):
        if row in leading and out:
            n = len(out)
            prev = out[-1].rstrip("\r\n") if n in joined else code_part(line_map[n])
            out[-1] = prev + " " + code_part(row).strip() + "\n"
            joined.add(n)
            stats["joined_lines"] += 1
            continue  # merged into the previous line: no line of its own in the new code
        out.append(line)
        line_map[len(out)] = row
    return "".join(out), line_map


def colorize_pattern(patterns, tags):
    """Optional coloring hook (used by ``syntax_import.idle``): color the ``|>`` operator."""
    patterns.append(r"(?P<PIPE_OPERATOR>\|>)")
    tags["PIPE_OPERATOR"] = "SYNTAX_EXT"


class _PipeRewriter(ast.NodeTransformer):
    def __init__(self, marker):
        self.marker = marker

    def _is_marker(self, node):
        return isinstance(node, ast.Name) and node.id == self.marker

    def visit_BinOp(self, node):
        self.generic_visit(node)
        left = node.left
        if (isinstance(node.op, ast.BitOr) and isinstance(left, ast.BinOp)
                and isinstance(left.op, ast.BitOr) and self._is_marker(left.right)):
            value, func = left.left, node.right
            if isinstance(func, ast.Call):
                for i, arg in enumerate(func.args):
                    if isinstance(arg, ast.Name) and arg.id == PLACEHOLDER:
                        func.args[i] = value
                        return ast.copy_location(func, node)
            return ast.copy_location(ast.Call(func=func, args=[value], keywords=[]), node)
        return node


def ast_editor(tree, line_map, context):
    marker = context.get(__name__, {}).get("marker", DEFAULT_MARKER)
    tree = _PipeRewriter(marker).visit(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == marker:
            # line numbers still refer to the modified code; the framework maps them to the original file
            raise SyntaxError("invalid use of |> (missing operand?)", (None, node.lineno, None, None))
    return tree
