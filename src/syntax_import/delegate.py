"""Delegation helpers: let a *composite syntax module* delegate to several syntax modules in order.

A file may contain only one ``syntax import``. To use several syntaxes at once, write a new syntax
module whose ``text_editor`` / ``ast_editor`` call :func:`delegate_text` / :func:`delegate_ast`::

    # mycombo.py
    from syntax_import import delegate_text, delegate_ast
    import pipe, unless

    MODULES = [pipe, unless]          # the order itself is a form of conflict resolution

    def text_editor(text, original_text, context):
        return delegate_text(MODULES, text, original_text, context)

    def ast_editor(tree, line_map, context):
        return delegate_ast(MODULES, tree, line_map, context)

or simply ``text_editor, ast_editor = make_composite(pipe, unless)``.

The context a sub-module receives keeps everything
syntax_import creates under the key ``"__all__"`` (``context["__all__"]``); a sub-module stores its own
data under ``context[__name__]``. ``context["__all__"]`` contains:

=====================  ==================================================================
key                    meaning
=====================  ==================================================================
``delegator``          name of the composite module that delegates
``delegation_chain``   tuple of delegators from the outermost one down to the current
                       composite (the sub-module itself is not included)
``index``              index of the current sub-module in the delegation list
``modules``            names of all modules in the delegation list (tuple)
``line_map``           LineMap: line of the text the sub-module receives -> line of original_text
``previous_steps``     list of :class:`DelegationStep` for the earlier steps (intermediate results)
``parent_context``     the context the composite module itself received
``shared``             a dict shared across all levels, for negotiation between modules
``stage``              ``"text"`` or ``"ast"``
``__inject__``         the dict injected into the final executed module as
                       ``__syntax_import_variables__``; it is the **same** dict object at every
                       level (write to ``__inject__.setdefault(__name__, {})``)
=====================  ==================================================================

A sub-module receives the **same** context dict in the text stage and the AST stage, so it can
record information in its text_editor and read it back in its ast_editor.
"""

import ast
import sys
import types
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from .core import (
    INJECT_KEY,
    PUBLIC_KEY,
    _lines,
    call_ast_editor,
    call_text_editor,
    check_syntax_module,
    inject_dict,
    load_syntax_module,
    public_context,
    remap_syntax_error,
)
from .linemap import LineMap, LineMapLike

__all__ = ["DelegationStep", "delegate_text", "delegate_ast", "make_composite"]

ModuleRef = Union[str, types.ModuleType, Any]
TextHookResult = Union[None, str, Tuple[str, Any]]


@dataclass
class DelegationStep:
    """Record of one sub-module run during the text stage."""

    index: int
    module: Any
    name: str
    input_text: str
    output_text: str
    line_map: LineMap      # output_text -> input_text (the map returned by the sub-module)
    cumulative: LineMap    # output_text -> the text the composite module received
    context: Dict[str, Any]


def _resolve(modules: Sequence[ModuleRef]) -> List[Any]:
    out = []
    for m in modules:
        if isinstance(m, str):
            out.append(load_syntax_module(m))
        else:
            check_syntax_module(m)
            out.append(m)
    return out


def _name(mod: Any) -> str:
    return getattr(mod, "__name__", repr(mod))


def _caller_name(depth: int = 2) -> str:
    try:
        return sys._getframe(depth).f_globals.get("__name__", "?")
    except Exception:  # pragma: no cover
        return "?"


def _apply_text_hook(res: TextHookResult, text: str, cum: LineMap, what: str) -> Tuple[str, LineMap]:
    """A hook returns None (unchanged), a str (new text, same line structure) or (str, line_map new->old)."""
    if res is None:
        return text, cum
    if isinstance(res, str):
        return res, cum
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], str):
        return res[0], LineMap.coerce(res[1]).compose(cum)
    raise TypeError("the %s hook must return None, a str or (str, line_map), got %r" % (what, type(res).__name__))


def delegate_text(
    modules: Sequence[ModuleRef],
    text: str,
    original_text: str,
    context: Dict[str, Any],
    *,
    before: Optional[Callable[[int, Any, str, Dict[str, Any]], TextHookResult]] = None,
    after: Optional[Callable[[DelegationStep], TextHookResult]] = None,
    owner: Optional[str] = None,
) -> Tuple[str, LineMap]:
    """Call each sub-module's ``text_editor`` in turn and return ``(new_text, line_map)``.

    * every sub-module receives the previous step's output, the **same** ``original_text`` and a
      fresh sub-context (whose ``["__all__"]`` holds the delegation info and the shared
      ``__inject__`` dict);
    * the returned ``line_map`` is the composition of all steps: new_text line -> line of the
      ``text`` passed to this function, which is exactly what a composite ``text_editor`` must return;
    * a ``SyntaxError`` raised by a sub-module is converted to line numbers of ``text``;
    * conflict-resolution hooks:

      - ``before(index, module, text, sub_context)``: rewrite a sub-module's input before it runs;
      - ``after(step)``: inspect / rewrite a sub-module's output after it ran;

      both may return ``None`` (no change), a ``str`` (new text with the same line structure) or
      ``(str, line_map)`` (line_map: new text -> text received by the hook).

    The run records (a list of :class:`DelegationStep`) are stored in ``context["__all__"]["delegation"]``
    for :func:`delegate_ast`.
    """
    mods = _resolve(modules)
    owner = owner or _caller_name()
    pub = public_context(context)
    inject = inject_dict(context)
    parent_map = LineMap.coerce(pub.get("line_map"))  # this composite's input text -> original_text
    chain = tuple(pub.get("delegation_chain", ())) + (owner,)
    shared = pub.setdefault("shared", {})
    names = tuple(_name(m) for m in mods)
    text_lines = _lines(text)

    steps: List[DelegationStep] = []
    cur_text = text
    cum = LineMap.identity()  # cur_text -> text
    for i, mod in enumerate(mods):
        sub_pub: Dict[str, Any] = {
            "delegator": owner,
            "delegation_chain": chain,
            "index": i,
            "modules": names,
            "line_map": cum.compose(parent_map),
            "previous_steps": list(steps),
            "parent_context": context,
            "shared": shared,
            "stage": "text",
            INJECT_KEY: inject,   # the same dict object at every level
        }
        sub: Dict[str, Any] = {PUBLIC_KEY: sub_pub}
        if before is not None:
            cur_text, cum = _apply_text_hook(before(i, mod, cur_text, sub), cur_text, cum, "before")
            sub_pub["line_map"] = cum.compose(parent_map)
        input_text = cur_text
        try:
            out_text, step_map = call_text_editor(mod, input_text, original_text, sub)
        except SyntaxError as exc:
            if exc.lineno:
                raise remap_syntax_error(exc, cum, _lines(input_text), text_lines, exc.filename,
                                         note="reported by %s" % _name(mod)) from None
            raise
        new_cum = step_map.compose(cum)
        step = DelegationStep(i, mod, _name(mod), input_text, out_text, step_map, new_cum, sub)
        if after is not None:
            out_text, new_cum = _apply_text_hook(after(step), out_text, new_cum, "after")
            step.output_text, step.cumulative = out_text, new_cum
        steps.append(step)
        cur_text, cum = out_text, new_cum

    pub["delegation"] = steps
    return cur_text, cum


def delegate_ast(
    modules: Sequence[ModuleRef],
    tree: ast.Module,
    line_map: LineMapLike,
    context: Dict[str, Any],
    *,
    before: Optional[Callable[[int, Any, ast.Module, Dict[str, Any]], Optional[ast.Module]]] = None,
    after: Optional[Callable[[int, Any, ast.Module, Dict[str, Any]], Optional[ast.Module]]] = None,
    reverse: bool = False,
    owner: Optional[str] = None,
) -> ast.Module:
    """Call each sub-module's ``ast_editor`` in turn and return the final ``ast.Module``.

    * every sub-module receives the same ``line_map`` as the composite: tree line -> original line;
    * if :func:`delegate_text` ran before, each sub-module gets back the same context it had in
      the text stage;
    * ``reverse=True`` calls the editors in reverse order (e.g. when an outer syntax must expand first);
    * ``before`` / ``after(index, module, tree, sub_context)`` hooks may return a new tree or None.
    """
    mods = _resolve(modules)
    owner = owner or _caller_name()
    line_map = LineMap.coerce(line_map)
    pub = public_context(context)
    steps: List[DelegationStep] = list(pub.get("delegation", ()))
    same_order = [s.module for s in steps] == mods

    def sub_context(i: int, mod: Any) -> Dict[str, Any]:
        if same_order:
            return steps[i].context
        for s in steps:
            if s.module is mod:
                return s.context
        return {PUBLIC_KEY: {
            "delegator": owner,
            "delegation_chain": tuple(pub.get("delegation_chain", ())) + (owner,),
            "index": i,
            "modules": tuple(_name(m) for m in mods),
            "line_map": LineMap.coerce(pub.get("line_map")),
            "previous_steps": [],
            "parent_context": context,
            "shared": pub.setdefault("shared", {}),
            INJECT_KEY: inject_dict(context),
        }}

    order = list(enumerate(mods))
    if reverse:
        order.reverse()
    for i, mod in order:
        sub = sub_context(i, mod)
        public_context(sub)["stage"] = "ast"
        if before is not None:
            res = before(i, mod, tree, sub)
            tree = tree if res is None else res
        tree = call_ast_editor(mod, tree, line_map, sub)
        if after is not None:
            res = after(i, mod, tree, sub)
            tree = tree if res is None else res
    return tree


def make_composite(
    *modules: ModuleRef,
    text_before: Optional[Callable[[int, Any, str, Dict[str, Any]], TextHookResult]] = None,
    text_after: Optional[Callable[[DelegationStep], TextHookResult]] = None,
    ast_before: Optional[Callable[[int, Any, ast.Module, Dict[str, Any]], Optional[ast.Module]]] = None,
    ast_after: Optional[Callable[[int, Any, ast.Module, Dict[str, Any]], Optional[ast.Module]]] = None,
    reverse_ast: bool = False,
    owner: Optional[str] = None,
) -> Tuple[Callable[[str, str, Dict[str, Any]], Any], Callable[[ast.Module, Any, Dict[str, Any]], ast.Module]]:
    """Build the ``(text_editor, ast_editor)`` pair of a composite module in one line::

        text_editor, ast_editor = make_composite("pkg.pipe", "pkg.unless")
    """
    owner = owner or _caller_name()

    def text_editor(text, original_text, context):
        return delegate_text(modules, text, original_text, context,
                             before=text_before, after=text_after, owner=owner)

    def ast_editor(tree, line_map, context):
        return delegate_ast(modules, tree, line_map, context,
                            before=ast_before, after=ast_after, reverse=reverse_ast, owner=owner)

    return text_editor, ast_editor
