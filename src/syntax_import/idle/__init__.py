"""syntax_import.idle -- an IDLE-like editor for files that start with ``syntax import``.

Steps: 1. "to python" (output of the syntax module's text_editor, plain Python coloring),
2. AST (``ast.parse`` of that code next to the tree after ast_editor), 3. run (with sys.argv).
Extra sys.path folders can be added (folder dialog only) and apply to all three steps, after the folders
of the file's startup config (``<name>_syntax_prepare.json``), which are listed first and locked. Steps 1
and 2 and the coloring run in a worker process; the editor itself never imports a syntax module.

Launch with ``python -m syntax_import.idle [file]`` or ``syntax-import-idle [file]``. The tkinter-free
logic lives in :mod:`syntax_import.idle.model`.
"""

from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> int:
    from .app import main as _main   # tkinter is only imported when the GUI starts
    return _main(argv)


__all__ = ["main"]
