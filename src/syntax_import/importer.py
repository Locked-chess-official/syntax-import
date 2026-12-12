"""Import hook: lets files with custom syntax (default extension ``.spy``) be imported like normal modules."""

import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from typing import Iterable, Optional, Sequence

from .core import _SHOW_ORIGINAL, _decode, exec_transformed, inject_variables, transform

__all__ = ["DEFAULT_EXTENSIONS", "SyntaxImportFinder", "SyntaxImportLoader",
           "install_import_hook", "uninstall_import_hook"]

DEFAULT_EXTENSIONS = (".spy",)


class SyntaxImportLoader(importlib.abc.Loader):
    def __init__(self, fullname: str, path: str, show: str = _SHOW_ORIGINAL):
        self.name = fullname
        self.path = path
        self.show = show

    def create_module(self, spec):
        return None  # use the default module creation

    def get_filename(self, fullname=None):
        return self.path

    def get_source(self, fullname=None):
        with open(self.path, "rb") as f:
            return _decode(f.read())

    def exec_module(self, module):
        with open(self.path, "rb") as f:
            data = f.read()
        result = transform(data, self.path, show=self.show)
        module.__file__ = self.path
        inject_variables(module.__dict__, result)
        exec(result.code, module.__dict__)


class SyntaxImportFinder(importlib.abc.MetaPathFinder):
    """Look for ``<name><extension>`` (or ``<name>/__init__<extension>``) on ``sys.path`` or a package ``__path__``."""

    def __init__(self, extensions: Sequence[str] = DEFAULT_EXTENSIONS, show: str = _SHOW_ORIGINAL):
        self.extensions = tuple(extensions)
        self.show = show

    def find_spec(self, fullname, path=None, target=None):
        name = fullname.rpartition(".")[2]
        normal = importlib.machinery.all_suffixes()
        for entry in (path if path is not None else sys.path):
            if not isinstance(entry, str):
                continue
            base = os.path.join(entry or ".", name)
            # a regular Python module/package in the same directory wins (.py takes precedence)
            if any(os.path.isfile(base + suf) or os.path.isfile(os.path.join(base, "__init__" + suf))
                   for suf in normal):
                return None
            for ext in self.extensions:
                init = os.path.join(base, "__init__" + ext)
                if os.path.isfile(init):
                    loader = SyntaxImportLoader(fullname, init, self.show)
                    return importlib.util.spec_from_file_location(
                        fullname, init, loader=loader, submodule_search_locations=[base])
                candidate = base + ext
                if os.path.isfile(candidate):
                    loader = SyntaxImportLoader(fullname, candidate, self.show)
                    return importlib.util.spec_from_file_location(fullname, candidate, loader=loader)
        return None


def install_import_hook(extensions: Iterable[str] = DEFAULT_EXTENSIONS, show: str = _SHOW_ORIGINAL) -> SyntaxImportFinder:
    """Install the import hook. Installing the same configuration twice is harmless.

    The finder is inserted before the standard ``PathFinder`` (otherwise a directory containing
    only ``__init__.spy`` would be picked up as a namespace package), but within each ``sys.path``
    entry it defers to a regular Python module or package of the same name.
    """
    extensions = tuple(extensions)
    for f in sys.meta_path:
        if isinstance(f, SyntaxImportFinder) and f.extensions == extensions and f.show == show:
            return f
    finder = SyntaxImportFinder(extensions, show)
    index = len(sys.meta_path)
    for i, f in enumerate(sys.meta_path):
        if f is importlib.machinery.PathFinder:
            index = i
            break
    sys.meta_path.insert(index, finder)
    return finder


def uninstall_import_hook(finder: Optional[SyntaxImportFinder] = None) -> None:
    """Remove the given (or every) syntax_import import hook."""
    sys.meta_path[:] = [f for f in sys.meta_path
                        if not (isinstance(f, SyntaxImportFinder) and (finder is None or f is finder))]
