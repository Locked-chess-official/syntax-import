"""Command-line entry point: ``python -m syntax_import [options] file [args...]`` (also ``syntax-import``)."""

import argparse
import os
import sys
import traceback

from . import core, importer
from .core import _SHOW_MODIFIED, _SHOW_ORIGINAL, SyntaxModuleError

_INTERNAL_FILES = {os.path.abspath(getattr(m, "__file__", "") or "") for m in (core, importer)}
_INTERNAL_FILES.add(os.path.abspath(__file__))


def _print_exception(exc: BaseException, colorize=True) -> None:
    tb = exc.__traceback__
    # drop the leading frames that belong to syntax_import itself so the traceback starts at the user's script
    while tb is not None and os.path.abspath(tb.tb_frame.f_code.co_filename) in _INTERNAL_FILES:
        tb = tb.tb_next
    colorize_kwargs = {}
    if sys.version_info >= (3, 13):
        colorize_kwargs["colorize"] = colorize
    traceback.print_exception(type(exc), exc, tb, **colorize_kwargs)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="syntax-import",
        description="Run an extended Python file that may start with a `syntax import module` directive.",
    )
    parser.add_argument("--show-modified", action="store_true",
                        help="show the modified code in tracebacks (default: the original file's code)")
    parser.add_argument("--dump", action="store_true",
                        help="print the transformed code and its line map instead of running it")
    parser.add_argument("--ext", action="append", default=None,
                        help="file extension recognized by the import hook (repeatable, default .spy)")
    parser.add_argument("--no-import-hook", action="store_true", help="do not install the import hook")
    parser.add_argument("--no-color", action="store_true", help="print tracebacks without ANSI color codes")
    parser.add_argument("file", help="file to run")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to the script")
    ns = parser.parse_args(argv)

    show = _SHOW_MODIFIED if ns.show_modified else _SHOW_ORIGINAL
    path = ns.file
    if not ns.no_import_hook:
        importer.install_import_hook(tuple(ns.ext or importer.DEFAULT_EXTENSIONS), show=show)
    script_dir = os.path.dirname(os.path.abspath(path))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        print("syntax-import: cannot open file %r: %s" % (path, exc), file=sys.stderr)
        return 2

    try:
        result = core.transform(data, path, show=show)
    except SyntaxError as exc:
        if type(exc) is not SyntaxError and not isinstance(exc, IndentationError):
            # display subclasses such as DirectiveError like a plain SyntaxError
            plain = SyntaxError(exc.msg, (exc.filename, exc.lineno, exc.offset, exc.text))
            if hasattr(exc, "end_lineno"):
                plain.end_lineno, plain.end_offset = exc.end_lineno, exc.end_offset
            exc = plain
        colorize_kwargs = {}
        if sys.version_info >= (3, 13):
            colorize_kwargs["colorize"] = not ns.no_color
        traceback.print_exception(type(exc), exc, None, **colorize_kwargs)
        return 1
    except SyntaxModuleError as exc:
        print("SyntaxModuleError: %s" % exc, file=sys.stderr)
        return 1

    if ns.dump:
        print("# ---- transformed code (syntax module: %s) ----" % (
            result.directive.module_name if result.directive else "none"))
        for i, line in enumerate(result.new_text.splitlines(), 1):
            print("%4d -> %-4s| %s" % (i, result.line_map.resolve(i), line))
        return 0

    try:
        core.exec_transformed(result, argv=[path] + list(ns.args))
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001  print the traceback and exit with 1, like python
        _print_exception(exc, colorize=not ns.no_color)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
