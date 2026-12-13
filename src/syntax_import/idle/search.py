"""Text search / replace for the editor window (no tkinter: usable and testable without a display).

A query is compiled to a :mod:`re` pattern according to the search mode, and the functions work on
plain strings with character offsets; :mod:`syntax_import.idle.app` converts offsets to Tk indexes
(:class:`LineIndex`).

Modes
    ``text``      the query is searched literally
    ``wildcard``  ``*`` matches any run of characters within a line and ``?`` one character; the rest is literal
    ``regex``     the query is a Python regular expression (``re`` module syntax, MULTILINE: ``^`` / ``$``
                 match at every line, ``.`` does not match a newline unless the pattern says ``(?s)``)

Options: case sensitivity, whole word (the match must not touch a word character on either side) and
wrap-around. In ``regex`` mode the replacement may use ``\\1`` / ``\\g<name>`` like :meth:`re.Match.expand`; in
the other modes it is literal.
"""

import bisect
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

__all__ = ["MODES", "MODE_LABELS", "SearchError", "SearchOptions", "compile_query", "find_all", "find_next",
           "expand_replacement", "replace_all", "LineIndex", "MAX_HIGHLIGHTS"]

MODES = ("text", "wildcard", "regex")
MODE_LABELS = {"text": "Plain text", "wildcard": "Wildcard (* ?)", "regex": "Regular expression"}
MAX_HIGHLIGHTS = 5000   # more matches than this are navigable but not all highlighted


class SearchError(ValueError):
    """An unusable query (empty, invalid regular expression, bad replacement template)."""


@dataclass
class SearchOptions:
    mode: str = "text"
    match_case: bool = False
    whole_word: bool = False
    wrap: bool = True


def compile_query(query: str, options: SearchOptions) -> "re.Pattern[str]":
    """The compiled pattern for ``query``; raises :class:`SearchError` if it is empty or invalid."""
    if not query:
        raise SearchError("nothing to search for")
    if options.mode == "text":
        body = re.escape(query)
    elif options.mode == "wildcard":
        body = "".join("[^\\n]*?" if ch == "*" else "[^\\n]" if ch == "?" else re.escape(ch) for ch in query)
    elif options.mode == "regex":
        body = query
    else:
        raise SearchError("unknown search mode %r" % (options.mode,))
    if options.whole_word:
        body = r"(?<!\w)(?:%s)(?!\w)" % body
    flags = re.MULTILINE | (0 if options.match_case else re.IGNORECASE)
    try:
        return re.compile(body, flags)
    except re.error as exc:
        pos = getattr(exc, "pos", None)
        where = " at position %d" % pos if pos is not None and options.mode == "regex" \
            and not options.whole_word else ""
        raise SearchError("invalid regular expression: %s%s" % (exc.msg, where)) from None
    except (OverflowError, RecursionError) as exc:   # pragma: no cover - pathological patterns
        raise SearchError("pattern too complex: %s" % exc) from None


def find_all(pattern: "re.Pattern[str]", text: str, limit: Optional[int] = None) -> List[Tuple[int, int]]:
    """Every (start, end) match, in order; at most ``limit`` of them."""
    out: List[Tuple[int, int]] = []
    for m in pattern.finditer(text):
        out.append((m.start(), m.end()))
        if limit is not None and len(out) >= limit:
            break
    return out


def find_next(pattern: "re.Pattern[str]", text: str, pos: int, backwards: bool = False,
              wrap: bool = True) -> Optional[Tuple[int, int, bool]]:
    """The next match after offset ``pos`` (forwards: starting at or after it; backwards: ending at or
    before it). Returns ``(start, end, wrapped)`` or None. An empty match exactly at ``pos`` is skipped,
    so repeating the search always moves on."""
    if not backwards:
        m = pattern.search(text, pos)
        if m is not None and m.start() == m.end() == pos:
            m = pattern.search(text, pos + 1) if pos < len(text) else None
        if m is not None:
            return m.start(), m.end(), False
        if wrap:
            m = pattern.search(text, 0)
            if m is not None:
                return m.start(), m.end(), True
        return None
    last = None
    for m in pattern.finditer(text):
        if m.end() > pos or (m.start() == m.end() == pos):
            break
        last = (m.start(), m.end())
    if last is not None:
        return last[0], last[1], False
    if wrap:
        last = None
        for m in pattern.finditer(text):
            last = (m.start(), m.end())
        if last is not None:
            return last[0], last[1], True
    return None


def expand_replacement(match: "re.Match[str]", replacement: str, mode: str) -> str:
    """What replaces ``match``: the template expanded (regex mode) or the literal text."""
    if mode != "regex":
        return replacement
    try:
        return match.expand(replacement)
    except (re.error, IndexError) as exc:
        raise SearchError("invalid replacement: %s" % exc) from None


def replace_all(pattern: "re.Pattern[str]", text: str, replacement: str, mode: str,
                limit: Optional[int] = None) -> List[Tuple[int, int, str]]:
    """The edits (start, end, new text) that replace every match, in text order. Raises
    :class:`SearchError` before anything is returned if the replacement template is invalid."""
    edits = []
    for m in pattern.finditer(text):
        edits.append((m.start(), m.end(), expand_replacement(m, replacement, mode)))
        if limit is not None and len(edits) >= limit:
            break
    return edits


class LineIndex:
    """Converts between character offsets in a string and Tk text indexes (``line.column``)."""

    def __init__(self, text: str):
        self._starts = [0]
        pos = text.find("\n")
        while pos != -1:
            self._starts.append(pos + 1)
            pos = text.find("\n", pos + 1)

    def to_index(self, offset: int) -> str:
        line = bisect.bisect_right(self._starts, offset)
        return "%d.%d" % (line, offset - self._starts[line - 1])

    def to_offset(self, index: str) -> int:
        line_text, col_text = index.split(".")
        line = max(1, min(int(line_text), len(self._starts)))
        return self._starts[line - 1] + int(col_text)
