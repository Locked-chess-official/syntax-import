"""Messages between the editor (GUI process) and its worker process (:mod:`syntax_import.idle.worker`).

Framing: every message is one JSON object, sent as the ASCII decimal length of its UTF-8 encoding,
a newline, and then exactly that many bytes. Requests carry an "id" and an "op"; the response to a
request carries the same "id". The worker keeps its real stdout for this channel only: anything a
syntax module prints to sys.stdout is captured per request and returned in the response's "output"
field; other output (fd 1, stderr) goes to the worker's stderr.

The dataclasses below are the plain-data form of the step results that cross the process
boundary; the GUI only ever sees these, never module objects.
"""

import json
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Dict, List, Optional, Tuple

__all__ = ["ProtocolError", "write_message", "read_message", "ErrorData", "ToPythonData", "AstData",
           "MAX_MESSAGE"]

MAX_MESSAGE = 512 * 1024 * 1024


class ProtocolError(Exception):
    """A malformed message on the channel."""


def write_message(stream: BinaryIO, obj: Dict[str, Any]) -> None:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    stream.write(b"%d\n" % len(data))
    stream.write(data)
    stream.flush()


def _read_exactly(stream: BinaryIO, n: int) -> bytes:
    chunks = []
    while n > 0:
        chunk = stream.read(n)
        if not chunk:
            raise ProtocolError("message truncated (channel closed)")
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def read_message(stream: BinaryIO) -> Optional[Dict[str, Any]]:
    """Read one message; None at a clean end of the channel."""
    header = stream.readline(32)
    if not header:
        return None
    if not header.endswith(b"\n") or not header[:-1].strip().isdigit():
        raise ProtocolError("bad message header %r" % header[:32])
    size = int(header)
    if size > MAX_MESSAGE:
        raise ProtocolError("message too large: %d bytes" % size)
    obj = json.loads(_read_exactly(stream, size).decode("utf-8"))
    if not isinstance(obj, dict):
        raise ProtocolError("a message must be a JSON object")
    return obj


# ErrorData.step of an error in the startup config (not a step-1 / step-2 error)
STARTUP_STEP = "startup config"


@dataclass
class ErrorData:
    """A failed step (see :class:`syntax_import.idle.model.StepError`), as plain data."""

    step: str                       # "to python", "AST", or "startup config" (STARTUP_STEP)
    stage: str                      # "directive", "syntax module", "text_editor", "ast.parse",
                                    # "ast_editor", or "worker" (the worker process failed);
                                    # for "startup config": "config", "paths" or "run"
    text: str                       # plain-text report (no ANSI escapes)
    filename: Optional[str] = None
    lineno: Optional[int] = None
    exc_type: str = ""
    message: str = ""
    tp_lines: List[int] = field(default_factory=list)      # step-2 error: lines of the to-python code
    source_lines: List[int] = field(default_factory=list)  # ... and all corresponding source lines
    to_python: Optional["ToPythonData"] = None             # step 1 result when step 1 succeeded

    @classmethod
    def from_step_error(cls, err: Any) -> "ErrorData":
        exc = err.exception
        message = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        return cls(err.step, err.stage, err.text, err.filename, err.lineno, type(exc).__name__, message or "",
                   list(getattr(err, "tp_lines", ())), list(getattr(err, "source_lines", ())))

    @classmethod
    def from_prepare_error(cls, exc: Any) -> "ErrorData":
        """A :class:`syntax_import.prepare.PrepareError` (the startup config ``<name>_syntax_prepare.json``)."""
        return cls(STARTUP_STEP, exc.stage, exc.report(), exc.file, None, type(exc).__name__,
                   "%s: %s" % (exc.entry, exc.message) if exc.entry else exc.message)

    @property
    def is_startup_error(self) -> bool:
        return self.step == STARTUP_STEP

    def to_dict(self) -> Dict[str, Any]:
        d = dict(self.__dict__)
        d["to_python"] = self.to_python.to_dict() if self.to_python is not None else None
        return d

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> Optional["ErrorData"]:
        if d is None:
            return None
        d = dict(d)
        d["to_python"] = ToPythonData.from_dict(d.get("to_python"))
        return cls(**d)


@dataclass
class ToPythonData:
    """Step 1 result: the "to python" code and its line map."""

    filename: str
    new_text: str
    rows: List[Tuple[int, Optional[int]]]          # (to-python line, original line or None)
    module_name: Optional[str] = None               # None: the file has no syntax import
    parse_error_msg: Optional[str] = None           # ast.parse of new_text failed
    parse_error_lineno: Optional[int] = None

    @property
    def has_directive(self) -> bool:
        return self.module_name is not None

    def mapping_rows(self) -> List[Tuple[int, Optional[int]]]:
        return list(self.rows)

    @classmethod
    def from_result(cls, res: Any) -> "ToPythonData":
        perr = res.parse_error
        return cls(res.filename, res.new_text, [tuple(r) for r in res.mapping_rows()], res.module_name,
                   perr.msg if perr is not None else None, perr.lineno if perr is not None else None)

    def to_dict(self) -> Dict[str, Any]:
        d = dict(self.__dict__)
        d["rows"] = [list(r) for r in self.rows]
        return d

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> Optional["ToPythonData"]:
        if d is None:
            return None
        d = dict(d)
        d["rows"] = [(r[0], r[1]) for r in d["rows"]]
        return cls(**d)


@dataclass
class AstData:
    """Step 2 result: the two tree dumps and their differences."""

    module_name: Optional[str]
    before_dump: str
    after_dump: str
    marks_before: Dict[int, str] = field(default_factory=dict)
    marks_after: Dict[int, str] = field(default_factory=dict)
    hunks: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.hunks)

    @classmethod
    def from_comparison(cls, cmp: Any) -> "AstData":
        name = cmp.to_python.module_name if cmp.to_python.module is not None else None
        return cls(name, cmp.before_dump, cmp.after_dump, dict(cmp.marks_before), dict(cmp.marks_after),
                   [tuple(h) for h in cmp.hunks])

    def to_dict(self) -> Dict[str, Any]:
        return {"module_name": self.module_name, "before_dump": self.before_dump, "after_dump": self.after_dump,
                "marks_before": {str(k): v for k, v in self.marks_before.items()},
                "marks_after": {str(k): v for k, v in self.marks_after.items()},
                "hunks": [list(h) for h in self.hunks]}

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> Optional["AstData"]:
        if d is None:
            return None
        return cls(d["module_name"], d["before_dump"], d["after_dump"],
                   {int(k): v for k, v in d["marks_before"].items()},
                   {int(k): v for k, v in d["marks_after"].items()},
                   [(h[0], h[1]) for h in d["hunks"]])
