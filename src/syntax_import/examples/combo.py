"""Example composite syntax module: enables both ``pipe`` and ``unless``.

A file may contain only one ``syntax import``, so to use both syntaxes we write a new module that
delegates to them.

Conflicts and how they are resolved
-----------------------------------
1. **Ordering conflict**: ``unless`` requires the colon of ``unless cond:`` to be on the same
   logical line, while ``pipe`` allows the condition to span several ``|>`` continuation lines::

       unless items
           |> len:
           ...

   If unless ran first it would see ``unless items`` without a colon and fail.
   Therefore **pipe runs first (joining continuation lines), then unless**.

2. **Marker conflict**: the marker name pipe uses in the text stage must survive until the AST
   stage. An ``after`` hook checks this, demonstrating how to detect and handle conflicts during
   delegation (if a later module altered the marker, we fail loudly).
"""

from syntax_import import delegate_ast, delegate_text

from . import pipe, unless

MODULES = [pipe, unless]   # the order is resolution #1


def _after_text(step):
    """Resolution #2: make sure pipe's marker is not damaged by later steps."""
    # context["__all__"]["shared"] is shared by all modules; keep our data under our own name
    mine = step.context["__all__"]["shared"].setdefault(__name__, {})
    if step.module is pipe:
        marker = step.context[pipe.__name__]["marker"]   # pipe stored it under its own module name
        mine["pipe_marker"] = marker
        mine["marker_count"] = step.output_text.count(marker)
    elif "pipe_marker" in mine:
        if step.output_text.count(mine["pipe_marker"]) != mine["marker_count"]:
            raise RuntimeError("module %s altered pipe's marker %r; the two conflict"
                               % (step.name, mine["pipe_marker"]))
    mine.setdefault("trace", []).append(step.name)
    return None  # output unchanged


def text_editor(text, original_text, context):
    return delegate_text(MODULES, text, original_text, context, after=_after_text)


def ast_editor(tree, line_map, context):
    return delegate_ast(MODULES, tree, line_map, context)


def colorize_pattern(patterns, tags):
    """Optional coloring hook: a composite module colors what its sub-modules color."""
    for mod in MODULES:
        hook = getattr(mod, "colorize_pattern", None)
        if hook is not None:
            hook(patterns, tags)
