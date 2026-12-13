"""syntax_import -- run "extended Python" code that starts with a ``syntax import`` directive.

Quick start::

    python -m syntax_import script.spy [args...]      # or: syntax-import script.spy

    import syntax_import
    syntax_import.run_file("script.spy")
    syntax_import.install_import_hook()   # afterwards ``import xxx`` can load xxx.spy
    syntax_import.apply_prepare("script.spy")   # apply script_syntax_prepare.json (paths, run)

See README.md for details.
"""

from .core import (
    INJECT_KEY,
    INJECT_VARIABLE,
    PUBLIC_KEY,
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
    inject_dict,
    inject_variables,
    load_syntax_module,
    modified_filename,
    new_context,
    parse_directive,
    public_context,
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
from .prepare import PrepareError
from .prepare import apply as apply_prepare

__version__ = "0.4.0"

__all__ = [
    "CurrentSource", "Directive", "DirectiveError", "SyntaxModuleError", "TransformResult",
    "call_ast_editor", "call_text_editor", "check_syntax_module", "compile_source", "exec_transformed",
    "get_current_source", "load_syntax_module", "modified_filename", "parse_directive",
    "remap_syntax_error", "remap_tree", "run_file", "run_source", "transform",
    "PUBLIC_KEY", "INJECT_KEY", "INJECT_VARIABLE", "new_context", "public_context", "inject_dict", "inject_variables",
    "DelegationStep", "delegate_ast", "delegate_text", "make_composite",
    "DEFAULT_EXTENSIONS", "SyntaxImportFinder", "SyntaxImportLoader",
    "install_import_hook", "uninstall_import_hook", "LineMap",
    "PrepareError", "apply_prepare",
]
