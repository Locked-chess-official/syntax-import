"""syntax_import -- run "extended Python" code that starts with a ``syntax import`` directive.

Quick start::

    python -m syntax_import script.spy [args...]      # or: syntax-import script.spy

    import syntax_import
    syntax_import.run_file("script.spy")
    syntax_import.install_import_hook()   # afterwards ``import xxx`` can load xxx.spy

See README.md for details.
"""

from .core import (
    CurrentSource,
    Directive,
    DirectiveError,
    SyntaxModuleError,
    TransformResult,
    call_ast_editor,
    call_text_editor,
    check_syntax_module,
    compile_source,
    exec_transformed,
    get_current_source,
    load_syntax_module,
    modified_filename,
    parse_directive,
    remap_syntax_error,
    remap_tree,
    run_file,
    run_source,
    transform,
)
from .delegate import DelegationStep, delegate_ast, delegate_text, make_composite
from .importer import (
    DEFAULT_EXTENSIONS,
    SyntaxImportFinder,
    SyntaxImportLoader,
    install_import_hook,
    uninstall_import_hook,
)
from .linemap import LineMap

__version__ = "0.1.0"

__all__ = [
    "CurrentSource", "Directive", "DirectiveError", "SyntaxModuleError", "TransformResult",
    "call_ast_editor", "call_text_editor", "check_syntax_module", "compile_source", "exec_transformed",
    "get_current_source", "load_syntax_module", "modified_filename", "parse_directive",
    "remap_syntax_error", "remap_tree", "run_file", "run_source", "transform",
    "DelegationStep", "delegate_ast", "delegate_text", "make_composite",
    "DEFAULT_EXTENSIONS", "SyntaxImportFinder", "SyntaxImportLoader",
    "install_import_hook", "uninstall_import_hook", "LineMap",
]
