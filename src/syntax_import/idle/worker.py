"""The editor's worker process: the only place where syntax modules are imported and run.

Started by the editor as ``python -m syntax_import.idle.worker [--script-dir DIR] [--path DIR]...``
(same interpreter as the editor). It puts the file's folder and the extra sys.path folders in front
of ``sys.path``, then answers requests (see :mod:`syntax_import.idle.protocol`) read from stdin:

* ``step1``  -- step 1 "to python" (code, line map, error with its stage);
* ``step2``  -- step 2, ast.parse of that code next to the tree after ast_editor; step 1 is taken
  from the worker's own :class:`~syntax_import.idle.model.Step1Cache`, so it only runs again if the
  text / file name changed;
* ``coloring`` -- the patterns / tags collected from the syntax module's colorize_pattern (data
  only; the editor compiles them);
* ``ping`` / ``shutdown``.

The worker keeps the modules it imported. The editor replaces the whole process (instead of trying
to un-import anything) on Clear cache, when the edited file's code changed since the worker last
processed it, and when the sys.path folders change. It exits when its stdin is closed, so it never
outlives the editor.
"""

import argparse
import contextlib
import io
import os
import sys
import traceback
from typing import Any, Dict, List, Optional

from . import model
from .protocol import AstData, ErrorData, ProtocolError, ToPythonData, read_message, write_message


class Worker:
    def __init__(self, front: List[str]):
        self.front = front
        self.cache = model.Step1Cache()

    def _cache_info(self) -> Dict[str, int]:
        return {"runs": self.cache.runs, "hits": self.cache.hits}

    def handle(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        op = msg.get("op")
        out = io.StringIO()
        resp: Dict[str, Any] = {"id": msg.get("id"), "ok": True}
        try:
            # what syntax modules print goes back with the response; their stderr goes to the
            # worker's stderr, which the editor shows when the worker crashes
            with contextlib.redirect_stdout(out):
                resp.update(self._dispatch(op, msg))
        except Exception:  # noqa: BLE001 - report instead of dying
            resp = {"id": msg.get("id"), "ok": False, "fatal": traceback.format_exc()}
        resp["output"] = out.getvalue()
        return resp

    def _dispatch(self, op: Any, msg: Dict[str, Any]) -> Dict[str, Any]:
        source = msg.get("source", "")
        filename = msg.get("filename") or model.UNTITLED
        if op == "ping":
            return {"pid": os.getpid(), "version": sys.version, "front": self.front}
        if op == "step1":
            res, err = self.cache.get(source, filename)
            return {"result": ToPythonData.from_result(res).to_dict() if res is not None else None,
                    "error": ErrorData.from_step_error(err).to_dict() if err is not None else None,
                    "cache": self._cache_info()}
        if op == "step2":
            res, err = self.cache.get(source, filename)
            cmp, err = model.step_ast_from(res, err, include_attributes=bool(msg.get("include_attributes")))
            error = ErrorData.from_step_error(err) if err is not None else None
            if error is not None and res is not None:
                # step 1 succeeded (maybe with an ast.parse error): the editor can still show the code
                error.to_python = ToPythonData.from_result(res)
            return {"result": AstData.from_comparison(cmp).to_dict() if cmp is not None else None,
                    "error": error.to_dict() if error is not None else None,
                    "cache": self._cache_info()}
        if op == "coloring":
            name, mods, error = model.syntax_modules_for_coloring(source, filename)
            spec = model.collect_colorize_patterns(mods, base_groups=msg.get("base_groups") or ())
            return {"module_name": name, "error": error,
                    "spec": {"patterns": spec.patterns, "tags": spec.tags, "sources": spec.sources,
                             "skipped": spec.skipped, "errors": spec.errors}}
        if op == "shutdown":
            return {}
        raise ValueError("unknown request %r" % (op,))


def _front(script_dir: Optional[str], paths: List[str]) -> List[str]:
    front: List[str] = []
    for p in ([script_dir] if script_dir else []) + paths:
        p = os.path.normpath(os.path.abspath(p))
        if os.path.normcase(p) not in {os.path.normcase(x) for x in front}:
            front.append(p)
    return front


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m syntax_import.idle.worker")
    parser.add_argument("--script-dir", default=None)
    parser.add_argument("--path", action="append", default=[])
    ns = parser.parse_args(argv)

    # The channel: the real stdin / stdout. Everything else written to fd 1 (C code, a module that
    # writes to sys.__stdout__) goes to stderr instead, and modules get an empty stdin.
    chan_in = os.fdopen(os.dup(0), "rb")
    chan_out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    sys.stdout = sys.__stdout__ = sys.stderr
    sys.stdin = sys.__stdin__ = open(os.devnull, "r")

    front = _front(ns.script_dir, ns.path)
    sys.path[:0] = front
    model.FORGET_IMPORTED = False        # keep imported modules: this process is replaced instead
    worker = Worker(front)
    while True:
        try:
            msg = read_message(chan_in)
        except (ProtocolError, ValueError) as exc:
            print("syntax_import worker: %s" % exc, file=sys.stderr)
            return 2
        if msg is None:                  # the editor closed the channel (or went away)
            return 0
        write_message(chan_out, worker.handle(msg))
        if msg.get("op") == "shutdown":
            return 0


if __name__ == "__main__":
    sys.exit(main())
