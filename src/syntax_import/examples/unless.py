"""Example syntax module (text level): ``unless cond:``  ->  ``if not (cond):``

Usage::

    syntax import syntax_import.examples.unless

    unless x > 0:
        print("x is not positive")
    else:
        print("x is positive")

Only line-local text replacement is done and the line structure is unchanged, so the line_map
is the identity; the ast_editor does nothing. This module can also be imported as a normal
module (e.g. ``from syntax_import.examples import unless``).
"""

import io
import tokenize

KEYWORD = "unless"

# when one of these follows ``unless`` it is a plain identifier (e.g. ``unless = 1``, ``unless.x``)
_NOT_KEYWORD_FOLLOW = {"=", ".", "(", "[", ",", ")", "]", ":", "+=", "-=", "*=", "/=", ";"}


def _logical_lines(text):
    toks = []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type in (tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT):
            continue
        if tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
            if toks:
                yield toks
            toks = []
            continue
        toks.append(tok)
    if toks:
        yield toks


def text_editor(text, original_text, context):
    """Rewrite every statement starting with ``unless`` to ``if not (...)``; return (new_code, line_map)."""
    lines = io.StringIO(text).readlines()
    edits = []  # (line, column, length to delete, text to insert)
    for toks in _logical_lines(text):
        head = toks[0]
        if head.type != tokenize.NAME or head.string != KEYWORD:
            continue
        if len(toks) > 1 and toks[1].type == tokenize.OP and toks[1].string in _NOT_KEYWORD_FOLLOW:
            continue
        depth = 0
        colon = None
        for tok in toks[1:]:
            if tok.type == tokenize.OP:
                if tok.string in "([{":
                    depth += 1
                elif tok.string in ")]}":
                    depth -= 1
                elif tok.string == ":" and depth == 0:
                    colon = tok
                    break
        if colon is None:
            row, col = head.start
            raise SyntaxError("'unless' statement is missing a colon ':'", (None, row, col + 1, lines[row - 1].rstrip("\n")))
        if colon is toks[1]:
            row, col = colon.start
            raise SyntaxError("'unless' statement is missing a condition", (None, row, col + 1, lines[row - 1].rstrip("\n")))
        edits.append((colon.start[0], colon.start[1], 0, ")"))
        length = len(KEYWORD)
        if toks[1].start[0] == head.start[0]:
            length = toks[1].start[1] - head.start[1]   # also replace the whitespace after 'unless'
        edits.append((head.start[0], head.start[1], length, "if not ("))
    # apply edits back to front so earlier columns stay valid
    for row, col, length, new in sorted(edits, reverse=True):
        line = lines[row - 1]
        lines[row - 1] = line[:col] + new + line[col + length:]
    new_text = "".join(lines)
    # line structure unchanged: line i -> line i (returning None would mean the same)
    line_map = list(range(1, len(lines) + 1))
    return new_text, line_map


def colorize_pattern(patterns, tags):
    """Optional coloring hook (used by ``syntax_import.idle``): color the ``unless`` keyword like
    a Python keyword when it starts a statement (same idea as idlelib's soft keywords)."""
    patterns.append(r"^[ \t]*(?P<UNLESS_KEYWORD>unless)\b(?![ \t]*(?:[=.(\[,)\]:;]|[-+*/%&|^@]=))")
    tags["UNLESS_KEYWORD"] = "KEYWORD"


def ast_editor(tree, line_map, context):
    """unless is handled entirely at the text level; the AST is returned unchanged."""
    return tree
