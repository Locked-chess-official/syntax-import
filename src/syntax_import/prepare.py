"""Startup config: ``<name>_syntax_prepare.json`` next to a file that is run as the main program.

For ``script.spy`` the config is ``script_syntax_prepare.json`` in the same folder (the name is the
file name without its extension, followed by ``_syntax_prepare.json``). It is a JSON object with two
optional keys::

    {
        "paths": ["lib", "../shared", "$(git rev-parse --show-toplevel)/tools"],
        "run": [{"module": "mysetup", "func": "init"},
                {"module": "pkg.helpers", "func": "Registry.default.load"}]
    }

* ``paths`` -- an array of strings: folders put in front of ``sys.path`` (in this order, before the
  script's own folder; duplicates are dropped, the first occurrence wins). A relative path is relative
  to the folder of the JSON file. An item that starts with ``$(command)`` takes its base from a
  command: the command runs in a shell (``/bin/sh`` or ``cmd.exe``) with the JSON file's folder as
  its working directory, and the first non-empty line of its standard output, stripped, is the base
  (relative to the JSON file's folder if it is not absolute). What follows the closing parenthesis
  must be empty or start with ``/`` (or a backslash) and is joined onto the base. ``$$(`` at the start
  stands for a literal ``$(``. Every result is normalised and made absolute. A command that fails
  (non-zero exit code, no output, or no answer within :data:`COMMAND_TIMEOUT` seconds) is an error
  that shows its standard error output.
* ``run`` -- an array of objects ``{"module": "...", "func": "..."}``. Each module is imported, the
  dotted name ``func`` is looked up one attribute at a time, and the result is called without
  arguments, in order, after ``paths`` were applied and before the script runs.

Any other key, a wrong type, an import or attribute error, a non-callable attribute or an exception
raised by the call is reported as a :class:`PrepareError` that names the JSON file and the entry.

Resolved paths are cached per (JSON file, its modification time and size, item); :func:`clear_cache`
forgets them (the editor's *Clear cache* does this). The config only applies to the file that is run
as the main program (the CLI, :func:`syntax_import.run_file` with ``prepare=True`` and the editor's
worker process); importing a ``.spy`` module through the import hook does not apply that module's
config.
"""

import importlib
import json
import os
import subprocess
import sys
import traceback
from dataclasses import dataclass, field
from typing import Any, Dict, List, MutableSequence, Optional, Tuple

__all__ = ["CONFIG_SUFFIX", "COMMAND_TIMEOUT", "PrepareError", "RunEntry", "PrepareConfig",
           "config_path_for", "find_config", "signature", "load_config", "split_command",
           "resolve_item", "resolve_paths", "insert_front", "run_entries", "apply", "clear_cache"]

CONFIG_SUFFIX = "_syntax_prepare.json"
COMMAND_TIMEOUT = 30.0
_KEYS = ("paths", "run")
_RUN_KEYS = ("module", "func")


class PrepareError(Exception):
    """An error in a startup config. ``file`` is the JSON file, ``entry`` the failing entry (such as
    ``"paths[1]"`` or ``"run[0] (...)"``, or ``None`` for the file as a whole), ``stage`` one of ``"config"``
    (reading / checking the file), ``"paths"`` or ``"run"``, and ``details`` an optional traceback or
    command output."""

    def __init__(self, file: str, entry: Optional[str], message: str, stage: str = "config",
                 details: str = ""):
        self.file = file
        self.entry = entry
        self.message = message
        self.stage = stage
        self.details = details
        super().__init__(file, entry, message)

    def __str__(self) -> str:
        where = "%s: %s" % (self.file, self.entry) if self.entry else self.file
        return "%s: %s" % (where, self.message)

    def report(self) -> str:
        """A plain-text report: what failed, where, and the details."""
        lines = ["Startup config error (%s)" % self.stage, "", "File:  %s" % self.file]
        if self.entry:
            lines.append("Entry: %s" % self.entry)
        lines += ["", self.message]
        if self.details:
            lines += ["", self.details.rstrip("\n")]
        return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class RunEntry:
    module: str
    func: str
    index: int

    @property
    def label(self) -> str:
        return "run[%d]" % self.index


@dataclass
class PrepareConfig:
    file: str                                        # absolute path of the JSON file
    paths: List[str] = field(default_factory=list)   # the items as written
    run: List[RunEntry] = field(default_factory=list)

    @property
    def folder(self) -> str:
        return os.path.dirname(self.file)


# --------------------------------------------------------------------------- finding and reading
def config_path_for(script: str) -> str:
    """The config file that belongs to ``script`` (whether it exists or not)."""
    script = os.path.abspath(script)
    stem = os.path.splitext(os.path.basename(script))[0]
    return os.path.join(os.path.dirname(script), stem + CONFIG_SUFFIX)


def find_config(script: Optional[str]) -> Optional[str]:
    """The existing config file of ``script``, or None."""
    if not script or script.startswith("<"):
        return None
    path = config_path_for(script)
    return path if os.path.isfile(path) else None


def signature(json_file: str) -> Optional[Tuple[str, int, int]]:
    """(normalised path, mtime in ns, size) of the config file, or None if it does not exist.
    A changed signature means the file changed."""
    try:
        st = os.stat(json_file)
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(json_file)), st.st_mtime_ns, st.st_size)


_JSON_TYPES = ((bool, "boolean"), (str, "string"), (int, "number"), (float, "number"),
               (list, "array"), (dict, "object"), (type(None), "null"))


def _json_type(value: Any) -> str:
    for t, name in _JSON_TYPES:
        if isinstance(value, t):
            return name
    return type(value).__name__


def _dotted(name: str) -> bool:
    return bool(name) and all(part.isidentifier() for part in name.split("."))


def _no_duplicates(pairs):
    seen: Dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate key %r" % key)
        seen[key] = value
    return seen


def load_config(json_file: str) -> PrepareConfig:
    """Read and check a config file. Raises :class:`PrepareError`."""
    json_file = os.path.abspath(json_file)

    def fail(entry, message):
        return PrepareError(json_file, entry, message, "config")

    try:
        with open(json_file, "rb") as f:
            raw = f.read()
    except OSError as exc:
        raise fail(None, "cannot read the file: %s" % exc) from None
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_no_duplicates)
    except UnicodeDecodeError as exc:
        raise fail(None, "the file is not UTF-8: %s" % exc) from None
    except ValueError as exc:            # json.JSONDecodeError and duplicate keys
        raise fail(None, "invalid JSON: %s" % exc) from None
    if not isinstance(data, dict):
        raise fail(None, "the top level must be a JSON object, not %s" % _json_type(data))
    for key in data:
        if key not in _KEYS:
            raise fail(key, "unknown key %r (allowed: %s)" % (key, ", ".join(_KEYS)))

    paths = data.get("paths", [])
    if not isinstance(paths, list):
        raise fail("paths", "must be an array of strings, not %s" % _json_type(paths))
    for i, item in enumerate(paths):
        if not isinstance(item, str):
            raise fail("paths[%d]" % i, "must be a string, not %s" % _json_type(item))
        if not item.strip():
            raise fail("paths[%d]" % i, "must not be empty")

    run = data.get("run", [])
    if not isinstance(run, list):
        raise fail("run", "must be an array of objects, not %s" % _json_type(run))
    entries = []
    for i, item in enumerate(run):
        where = "run[%d]" % i
        if not isinstance(item, dict):
            raise fail(where, "must be an object with the keys \"module\" and \"func\", not %s" % _json_type(item))
        for key in item:
            if key not in _RUN_KEYS:
                raise fail(where, "unknown key %r (allowed: module, func)" % key)
        for key in _RUN_KEYS:
            if key not in item:
                raise fail(where, "the key %r is missing" % key)
            value = item[key]
            if not isinstance(value, str):
                raise fail("%s.%s" % (where, key), "must be a string, not %s" % _json_type(value))
            if not _dotted(value):
                raise fail("%s.%s" % (where, key), "%r is not a dotted name (identifiers separated by dots)" % value)
        entries.append(RunEntry(item["module"], item["func"], i))
    return PrepareConfig(json_file, list(paths), entries)


# --------------------------------------------------------------------------- paths
def split_command(item: str) -> Tuple[Optional[str], str]:
    """``(command, rest)`` for ``"$(command)rest"``, ``(None, item)`` for a plain path; ``"$$(..."``
    gives ``(None, "$(...")``. Parentheses inside the command must be balanced (quoted ones are
    ignored). Raises ValueError for ``$(`` without its closing parenthesis or an empty command."""
    if item.startswith("$$("):
        return None, item[1:]
    if not item.startswith("$("):
        return None, item
    depth = 0
    quote = None
    for i in range(1, len(item)):
        ch = item[i]
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                command = item[2:i].strip()
                if not command:
                    raise ValueError("empty command in $( )")
                return command, item[i + 1:]
    raise ValueError("$( without its closing parenthesis")


def _kill_tree(proc: "subprocess.Popen") -> None:
    """Stop the shell and whatever it started (a timed-out command must not linger)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_command(command: str, cwd: str, timeout: float) -> str:
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        # no console window flashes up when the editor (pythonw) resolves a path
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True      # its own process group: a timeout kills all of it
    try:
        proc = subprocess.Popen(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **kwargs)
    except OSError as exc:
        raise ValueError("cannot run the command %r: %s" % (command, exc), "") from None
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            _, err_b = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            err_b = b""
        raise ValueError("the command %r did not finish within %g s" % (command, timeout),
                         err_b.decode(errors="replace").strip()) from None
    out = out_b.decode(errors="replace")
    err = err_b.decode(errors="replace").strip()
    if proc.returncode != 0:
        raise ValueError("the command %r failed with exit code %s" % (command, proc.returncode), err)
    for line in out.splitlines():
        if line.strip():
            return line.strip()
    raise ValueError("the command %r printed nothing on its standard output" % command, err)


def resolve_item(item: str, folder: str, timeout: float = COMMAND_TIMEOUT) -> str:
    """Resolve one ``paths`` item (see the module docstring) relative to ``folder``. Raises
    ValueError(message, details)."""
    try:
        command, rest = split_command(item)
    except ValueError as exc:
        raise ValueError(str(exc), "") from None
    if command is None:
        path = os.path.join(folder, rest)
    else:
        if rest and rest[0] not in "/\\":
            raise ValueError("after $(...) only a path starting with / may follow, not %r" % rest, "")
        base = _run_command(command, folder, timeout)
        path = os.path.join(folder, base)
        rest = rest.lstrip("/\\")
        if rest:
            path = os.path.join(path, rest)
    return os.path.normpath(os.path.abspath(path))


_CACHE: Dict[Tuple[Any, str], str] = {}


def clear_cache() -> None:
    """Forget every resolved path (the commands run again next time)."""
    _CACHE.clear()


def resolve_paths(config: PrepareConfig, timeout: float = COMMAND_TIMEOUT) -> List[str]:
    """The resolved ``paths`` of a config, without duplicates. Results are cached per (file signature,
    item); failures are not. Raises :class:`PrepareError`."""
    sig = signature(config.file)
    result: List[str] = []
    seen = set()
    for i, item in enumerate(config.paths):
        key = (sig, item)
        path = _CACHE.get(key)
        if path is None:
            try:
                path = resolve_item(item, config.folder, timeout)
            except ValueError as exc:
                message, details = exc.args if len(exc.args) == 2 else (str(exc), "")
                raise PrepareError(config.file, "paths[%d]" % i, "%s (item %r)" % (message, item), "paths",
                                   "standard error of the command:\n" + details if details else "") from None
            _CACHE[key] = path
        norm = os.path.normcase(path)
        if norm not in seen:
            seen.add(norm)
            result.append(path)
    return result


def insert_front(paths: List[str], target: Optional[MutableSequence] = None) -> None:
    """Put ``paths`` in front of ``target`` (default ``sys.path``) in this order; other occurrences of
    the same folders are removed from ``target``."""
    target = sys.path if target is None else target
    keys = {os.path.normcase(os.path.normpath(os.path.abspath(p))) for p in paths}
    keep = [e for e in target
            if not (isinstance(e, str) and e and os.path.normcase(os.path.normpath(os.path.abspath(e))) in keys)]
    target[:] = list(paths) + keep
    importlib.invalidate_caches()


# --------------------------------------------------------------------------- run
def _format_tb(exc: BaseException) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


def run_entries(config: PrepareConfig) -> None:
    """Import, look up and call every ``run`` entry in order. Raises :class:`PrepareError`."""
    for entry in config.run:
        what = "%s (module %r, func %r)" % (entry.label, entry.module, entry.func)

        def fail(message, details=""):
            return PrepareError(config.file, what, message, "run", details)

        try:
            obj = importlib.import_module(entry.module)
        except ImportError as exc:
            missing = isinstance(exc, ModuleNotFoundError) and exc.name == entry.module
            raise fail("module %r not found" % entry.module if missing else
                       "importing module %r failed: %s: %s" % (entry.module, type(exc).__name__, exc),
                       "" if missing else _format_tb(exc)) from None
        except Exception as exc:  # noqa: BLE001 - any error while the module runs
            raise fail("importing module %r failed: %s: %s" % (entry.module, type(exc).__name__, exc),
                       _format_tb(exc)) from None
        walked = entry.module
        for part in entry.func.split("."):
            try:
                obj = getattr(obj, part)
            except AttributeError:
                raise fail("%s has no attribute %r (looking up %r)" % (walked, part, entry.func)) from None
            except Exception as exc:  # noqa: BLE001 - a property that raised
                raise fail("getting %s.%s failed: %s: %s" % (walked, part, type(exc).__name__, exc),
                           _format_tb(exc)) from None
            walked += "." + part
        if not callable(obj):
            raise fail("%s is not callable (it is a %s)" % (walked, type(obj).__name__))
        try:
            obj()
        except Exception as exc:  # noqa: BLE001
            raise fail("%s() raised %s: %s" % (walked, type(exc).__name__, exc), _format_tb(exc)) from None


def apply(script: str, timeout: float = COMMAND_TIMEOUT,
          target: Optional[MutableSequence] = None) -> Optional[PrepareConfig]:
    """Apply the config of ``script`` if it has one: resolve ``paths`` and put them in front of
    ``sys.path`` (or ``target``), then call the ``run`` entries. Returns the config or None.
    Raises :class:`PrepareError`."""
    json_file = find_config(script)
    if json_file is None:
        return None
    config = load_config(json_file)
    insert_front(resolve_paths(config, timeout), target)
    run_entries(config)
    return config
