"""Editor side of the worker process (tkinter-free, headless-testable).

:class:`WorkerProcess` starts ``python -m syntax_import.idle.worker`` and exchanges messages with it
(with a timeout). :class:`WorkerSession` adds the restart policy the editor uses:

* the worker is started lazily, and again after it crashed or timed out;
* it is replaced (killed, new process) when the sys.path folders or the file's folder changed,
  when the file's startup config (``<name>_syntax_prepare.json``) changed, when the edited file's
  code changed since the worker last processed it (steps 1 and 2), and on
  :meth:`WorkerSession.clear` (Clear cache).

The startup config's ``paths`` are resolved here (:meth:`WorkerSession.prepare_state`; commands run in
this process, the results are cached until Clear cache or a change of the JSON file) and passed to
the worker, which calls its ``run`` entries. Errors are returned as "startup config" errors.

The GUI process itself never imports syntax modules.
"""

import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .. import prepare
from . import model
from .protocol import AstData, ErrorData, ProtocolError, ToPythonData, read_message, write_message

__all__ = ["WorkerError", "WorkerTimeout", "WorkerCrashed", "WorkerProcess", "WorkerSession",
           "PrepareState", "DEFAULT_TIMEOUT", "COLORING_TIMEOUT"]

DEFAULT_TIMEOUT = 30.0      # seconds for step 1 / step 2
COLORING_TIMEOUT = 10.0
_EOF = object()


class WorkerError(Exception):
    """The worker process failed (crashed, hung, or broke the protocol)."""


class WorkerTimeout(WorkerError):
    pass


class WorkerCrashed(WorkerError):
    pass


def _python(python: Optional[str]) -> str:
    python = python or sys.executable
    if os.path.basename(python).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(python), "python.exe")
        if os.path.isfile(console):
            python = console
    return python


@dataclass(frozen=True)
class PrepareState:
    """The startup config of the edited file as the editor sees it."""

    file: Optional[str] = None                     # the JSON file, None: the file has no config
    signature: Optional[Tuple[str, int, int]] = None
    paths: Tuple[str, ...] = ()                    # resolved, in order (empty after an error)
    error: Optional[ErrorData] = None              # reading the file or resolving a path failed

    @property
    def key(self) -> Optional[Tuple[Any, ...]]:
        """What the worker depends on: a different key means a new worker."""
        if self.file is None:
            return None
        return (self.file, self.signature, self.paths, self.error is not None)


class WorkerProcess:
    """One running worker process."""

    def __init__(self, extra_paths: Iterable[str] = (), script_dir: Optional[str] = None,
                 python: Optional[str] = None, prepare_file: Optional[str] = None,
                 prepare_paths: Iterable[str] = ()):
        self.extra_paths = [os.path.normpath(os.path.abspath(p)) for p in extra_paths]
        self.script_dir = script_dir
        self.prepare_file = prepare_file
        self.prepare_paths = list(prepare_paths)
        cmd = [_python(python), "-m", "syntax_import.idle.worker"]
        if script_dir:
            cmd += ["--script-dir", script_dir]
        for p in self.extra_paths:
            cmd += ["--path", p]
        if prepare_file:
            cmd += ["--prepare", prepare_file]
            for p in self.prepare_paths:
                cmd += ["--prepare-path", p]
        env = dict(os.environ)
        parts = [model.package_root()] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env["PYTHONIOENCODING"] = "utf-8"
        env["NO_COLOR"] = "1"
        env["PYTHON_COLORS"] = "0"
        env.pop("FORCE_COLOR", None)
        self._stderr = tempfile.TemporaryFile()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cwd = script_dir if script_dir and os.path.isdir(script_dir) else None
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._stderr,
                                     cwd=cwd, env=env, creationflags=flags)
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._next_id = 0
        self._reader = threading.Thread(target=self._read_loop, name="syntax_import-worker-reader", daemon=True)
        self._reader.start()

    @property
    def pid(self) -> int:
        return self.proc.pid

    def alive(self) -> bool:
        return self.proc.poll() is None

    def _read_loop(self) -> None:
        stream = self.proc.stdout
        try:
            while True:
                msg = read_message(stream)
                if msg is None:
                    break
                self._queue.put(msg)
        except (ProtocolError, ValueError, OSError) as exc:
            self._queue.put(exc)
        finally:
            self._queue.put(_EOF)

    def stderr_tail(self, limit: int = 4000) -> str:
        try:
            self._stderr.flush()
            size = self._stderr.seek(0, os.SEEK_END)
            self._stderr.seek(max(0, size - limit))
            return self._stderr.read().decode("utf-8", "replace")
        except (OSError, ValueError):
            return ""

    def request(self, op: str, timeout: float = DEFAULT_TIMEOUT, **fields: Any) -> Dict[str, Any]:
        """Send a request and wait for its response. Raises :class:`WorkerTimeout` (the worker is
        killed) or :class:`WorkerCrashed`."""
        if not self.alive():
            raise WorkerCrashed(self._crash_message())
        self._next_id += 1
        rid = self._next_id
        try:
            write_message(self.proc.stdin, dict(fields, id=rid, op=op))
        except (OSError, ValueError):
            raise WorkerCrashed(self._crash_message()) from None
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            try:
                msg = self._queue.get(timeout=max(0.0, remaining))
            except queue.Empty:
                self.kill()
                raise WorkerTimeout("the worker process did not answer within %g s and was stopped" % timeout) from None
            if msg is _EOF or isinstance(msg, Exception):
                why = "" if msg is _EOF else " (%s)" % msg
                raise WorkerCrashed(self._crash_message() + why)
            if msg.get("id") == rid:
                return msg

    def _crash_message(self) -> str:
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.kill()
            code = self.proc.returncode
        text = "the worker process exited unexpectedly (exit code %s)" % code
        tail = self.stderr_tail().strip()
        if tail:
            text += "\n\nIts last output:\n" + tail
        self.kill()
        return text

    def kill(self) -> None:
        """Stop the process now (no orphans) and release its pipes."""
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:   # pragma: no cover
            pass
        self._close_pipes()

    def close(self, timeout: float = 3.0) -> None:
        """Ask the worker to end (by closing its stdin), kill it if it does not."""
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
        self.kill()

    def _close_pipes(self) -> None:
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        if self._reader is not threading.current_thread():
            self._reader.join(timeout=5)
        try:
            self._stderr.close()
        except OSError:
            pass


def _worker_error(step: str, exc: BaseException) -> ErrorData:
    text = "Transformation error in step %s (worker)\n\n%s\n" % (step, exc)
    first = (str(exc).splitlines() or [""])[0]
    return ErrorData(step, "worker", text, None, None, type(exc).__name__, first)


class WorkerSession:
    """The editor's worker, with its restart policy (see the module docstring)."""

    def __init__(self, python: Optional[str] = None, timeout: float = DEFAULT_TIMEOUT,
                 coloring_timeout: float = COLORING_TIMEOUT):
        self.python = python
        self.timeout = timeout
        self.coloring_timeout = coloring_timeout
        self.worker: Optional[WorkerProcess] = None
        self.generation = 0                 # increases with every new worker process
        self.restart_reasons: List[str] = []
        self.last_cache: Dict[str, int] = {}
        self.last_output = ""
        self._config: Optional[Tuple[Any, ...]] = None
        self._processed: Optional[Tuple[str, str]] = None    # (source, filename) last sent to steps
        self._prepare: PrepareState = PrepareState()          # last startup config state
        self._filename: str = model.UNTITLED

    # -- process management
    @staticmethod
    def _config_for(filename: str, extra_paths: Iterable[str]) -> Tuple[Tuple[str, ...], Optional[str]]:
        return (tuple(os.path.normpath(os.path.abspath(p)) for p in extra_paths), model._script_dir(filename))

    def prepare_state(self, filename: str) -> PrepareState:
        """The startup config of ``filename``: its resolved paths or its error. Kept while the JSON file
        is unchanged (same modification time and size); :meth:`clear` forgets it."""
        json_file = prepare.find_config(filename) if filename and filename != model.UNTITLED else None
        if json_file is None:
            state = PrepareState()
        else:
            sig = prepare.signature(json_file)
            old = self._prepare
            if old.file == json_file and old.signature == sig:
                return old
            try:
                state = PrepareState(json_file, sig, tuple(prepare.resolve_paths(prepare.load_config(json_file))))
            except prepare.PrepareError as exc:
                state = PrepareState(json_file, sig, (), ErrorData.from_prepare_error(exc))
        self._prepare = state
        return state

    def _full_config(self, filename: str, extra_paths: Iterable[str]) -> Tuple[Any, ...]:
        self._filename = filename
        return self._config_for(filename, extra_paths) + (self.prepare_state(filename),)

    @property
    def pid(self) -> Optional[int]:
        return self.worker.pid if self.worker is not None else None

    def _spawn(self, config, reason: str) -> None:
        self._stop()
        state = config[2] if len(config) > 2 else PrepareState()
        ok = state.file is not None and state.error is None
        self.worker = WorkerProcess(config[0], config[1], self.python, state.file if ok else None,
                                    state.paths if ok else ())
        self._config = config
        self._processed = None
        self.last_cache = {}
        self.generation += 1
        self.restart_reasons.append(reason)

    def _stop(self) -> None:
        if self.worker is not None:
            self.worker.close()
            self.worker = None

    def restart(self, reason: str = "restart", filename: Optional[str] = None,
                extra_paths: Optional[Iterable[str]] = None) -> None:
        """Replace the worker by a new process now."""
        if filename is not None or extra_paths is not None or self._config is None:
            config = self._full_config(filename or model.UNTITLED, extra_paths or ())
        else:
            config = self._full_config(self._filename, self._config[0])
        self._spawn(config, reason)

    def clear(self, filename: Optional[str] = None, extra_paths: Optional[Iterable[str]] = None) -> None:
        """Clear cache: a fresh worker process (no imported syntax modules, empty step-1 cache); the
        startup config is read again and its paths are computed again (commands run again)."""
        prepare.clear_cache()
        self._prepare = PrepareState()
        self.restart("Clear cache", filename, extra_paths)

    def ensure(self, filename: str, extra_paths: Iterable[str], source: Optional[str] = None) -> None:
        """Make sure a suitable worker runs; replace it if its folders differ or (when source is
        given) the edited file's code changed since the worker last processed it."""
        config = self._full_config(filename, extra_paths)
        if self.worker is None:
            self._spawn(config, "start")
        elif not self.worker.alive():
            self._spawn(config, "the worker process had exited")
        elif config[0] != self._config[0]:
            self._spawn(config, "sys.path folders changed")
        elif config[1] != self._config[1]:
            self._spawn(config, "the file's folder changed")
        elif config[2].key != self._config[2].key:
            self._spawn(config, "the startup config changed")
        elif source is not None and self._processed is not None and self._processed != (source, filename):
            self._spawn(config, "the file's code changed")

    def close(self) -> None:
        self._stop()

    # -- requests
    def _request(self, step: str, op: str, timeout: float, **fields: Any
                 ) -> Tuple[Optional[Dict[str, Any]], Optional[ErrorData]]:
        try:
            resp = self.worker.request(op, timeout, **fields)
        except WorkerError as exc:
            self._stop()                     # a new worker is started by the next request
            return None, _worker_error(step, exc)
        self.last_output = resp.get("output", "")
        if not resp.get("ok"):
            return None, _worker_error(step, WorkerError("internal error in the worker process:\n" + resp.get("fatal", "")))
        self.last_cache = resp.get("cache", self.last_cache)
        return resp, None

    def step_to_python(self, source: str, filename: str = model.UNTITLED, extra_paths: Iterable[str] = ()
                       ) -> Tuple[Optional[ToPythonData], Optional[ErrorData]]:
        state = self.prepare_state(filename)
        if state.error is not None:
            return None, state.error
        self.ensure(filename, extra_paths, source)
        resp, err = self._request("to python", "step1", self.timeout, source=source, filename=filename)
        if resp is None:
            return None, err
        self._processed = (source, filename)
        return ToPythonData.from_dict(resp["result"]), ErrorData.from_dict(resp["error"])

    def step_ast(self, source: str, filename: str = model.UNTITLED, extra_paths: Iterable[str] = (),
                 include_attributes: bool = False) -> Tuple[Optional[AstData], Optional[ErrorData]]:
        state = self.prepare_state(filename)
        if state.error is not None:
            return None, state.error
        self.ensure(filename, extra_paths, source)
        resp, err = self._request("AST", "step2", self.timeout, source=source, filename=filename,
                                  include_attributes=include_attributes)
        if resp is None:
            return None, err
        self._processed = (source, filename)
        return AstData.from_dict(resp["result"]), ErrorData.from_dict(resp["error"])

    def coloring(self, source: str, filename: str = model.UNTITLED, extra_paths: Iterable[str] = (),
                 base_groups: Iterable[str] = ()) -> Tuple[Optional[str], model.ColorizeSpec, Optional[str]]:
        """(module name, ColorizeSpec, error message). Does not count as processing the file's
        code, so typing does not restart the worker."""
        state = self.prepare_state(filename)
        if state.error is not None:
            return None, model.ColorizeSpec(), "startup config: " + state.error.message
        self.ensure(filename, extra_paths)
        resp, err = self._request("coloring", "coloring", self.coloring_timeout, source=source,
                                  filename=filename, base_groups=list(base_groups))
        if resp is None:
            return None, model.ColorizeSpec(), err.message
        return resp["module_name"], model.ColorizeSpec(**resp["spec"]), resp["error"]
