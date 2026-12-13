"""Import hook: lets files with custom syntax (default extension ``.spy``) be imported like normal modules.

The hook lives in ``sys.path_hooks`` (not in ``sys.meta_path``): :func:`install_import_hook` puts one
path hook at ``sys.path_hooks[0]`` that creates, for every directory on ``sys.path`` (or in a package's
``__path__``), a :class:`importlib.machinery.FileFinder` that knows the standard loaders (extension
modules, ``.py``, ``.pyc``) followed by :class:`SyntaxImportLoader` for the installed extensions. So
``.spy`` files are found by the standard ``PathFinder``, in ``sys.path`` order, with the same directory
caching as ``.py`` files, and within one directory a regular module or package of the same name wins.
"""

import functools
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from typing import Iterable, List, Optional, Sequence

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


def _normal_suffixes() -> List[str]:
    return list(importlib.machinery.all_suffixes())


class SyntaxImportFinder(importlib.abc.MetaPathFinder):
    """One installed configuration of the import hook (extensions and traceback mode).

    :func:`install_import_hook` returns it and registers it with the ``sys.path_hooks`` hook; it is not
    put in ``sys.meta_path``. :meth:`find_spec` still works when called directly: it looks for
    ``<name><extension>`` (or ``<name>/__init__<extension>``) on ``sys.path`` or a package ``__path__``."""

    def __init__(self, extensions: Sequence[str] = DEFAULT_EXTENSIONS, show: str = _SHOW_ORIGINAL):
        self.extensions = tuple(extensions)
        self.show = show

    def loader_details(self):
        """``(loader factory, suffixes)`` for :class:`importlib.machinery.FileFinder`."""
        return functools.partial(SyntaxImportLoader, show=self.show), list(self.extensions)

    def find_spec(self, fullname, path=None, target=None):
        name = fullname.rpartition(".")[2]
        normal = _normal_suffixes()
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


# The installed configurations, in installation order (the first one wins for an extension).
_INSTALLED: List[SyntaxImportFinder] = []


def _standard_loader_details():
    get = getattr(getattr(importlib, "_bootstrap_external", None), "_get_supported_file_loaders", None)
    if get is not None:
        try:
            return list(get())
        except Exception:  # noqa: BLE001 - private API: fall back to the documented loaders
            pass
    m = importlib.machinery
    return [(m.ExtensionFileLoader, m.EXTENSION_SUFFIXES), (m.SourceFileLoader, m.SOURCE_SUFFIXES),
            (m.SourcelessFileLoader, m.BYTECODE_SUFFIXES)]


class SyntaxFileFinder(importlib.machinery.FileFinder):
    """The FileFinder the hook creates: standard loaders plus the syntax_import loaders.

    One difference to a plain FileFinder: a package whose
    only ``__init__`` is a syntax file (``pkg/__init__.spy``) does not hide a regular module of the same
    name in the same directory (``pkg.py``)."""

    def find_spec(self, fullname, target=None):
        spec = super().find_spec(fullname, target)
        if (spec is not None and isinstance(spec.loader, SyntaxImportLoader)
                and spec.submodule_search_locations is not None):
            tail = fullname.rpartition(".")[2]
            if any(os.path.isfile(os.path.join(self.path, tail + suf)) for suf in _normal_suffixes()):
                regular = importlib.machinery.FileFinder(self.path, *_standard_loader_details())
                other = regular.find_spec(fullname, target)
                if other is not None and other.loader is not None:
                    return other
        return spec


def _syntax_path_hook(path):
    if not os.path.isdir(path or os.getcwd()):
        raise ImportError("only directories are supported", path=path)
    details = _standard_loader_details()
    taken = set(_normal_suffixes())
    for finder in _INSTALLED:
        factory, suffixes = finder.loader_details()
        suffixes = [s for s in suffixes if s not in taken]
        taken.update(suffixes)
        if suffixes:
            details.append((factory, suffixes))
    return SyntaxFileFinder(path, *details)


_syntax_path_hook._syntax_import_hook = True  # type: ignore[attr-defined]


def _is_our_hook(hook) -> bool:
    return getattr(hook, "_syntax_import_hook", False)


def _forget_cached_finders() -> None:
    """Drop the cached finders of directory entries, so the next import builds them with (or, after
    uninstalling, without) the syntax loaders."""
    cache = sys.path_importer_cache
    for key, value in list(cache.items()):
        if value is None or isinstance(value, importlib.machinery.FileFinder):
            cache.pop(key, None)
    importlib.invalidate_caches()


def install_import_hook(extensions: Iterable[str] = DEFAULT_EXTENSIONS, show: str = _SHOW_ORIGINAL) -> SyntaxImportFinder:
    """Install the import hook. Installing the same configuration twice is harmless (the first
    :class:`SyntaxImportFinder` is returned again).

    The hook is a ``sys.path_hooks`` entry (see the module docstring); ``sys.path_importer_cache`` is
    cleared for directory entries so that already-visited folders pick it up."""
    extensions = tuple(extensions)
    finder = next((f for f in _INSTALLED if f.extensions == extensions and f.show == show), None)
    if finder is None:
        finder = SyntaxImportFinder(extensions, show)
        _INSTALLED.append(finder)
    # exactly one hook, ours, in front (an earlier copy of this module may have left its own)
    sys.path_hooks[:] = [_syntax_path_hook] + [h for h in sys.path_hooks if not _is_our_hook(h)]
    _forget_cached_finders()
    return finder


def uninstall_import_hook(finder: Optional[SyntaxImportFinder] = None) -> None:
    """Remove the given (or every) syntax_import import hook configuration; when none is left the
    path hook itself is removed."""
    _INSTALLED[:] = [f for f in _INSTALLED if not (finder is None or f is finder)]
    # finders of this class that were put in sys.meta_path by hand go as well
    sys.meta_path[:] = [f for f in sys.meta_path
                        if not (isinstance(f, SyntaxImportFinder) and (finder is None or f is finder))]
    if not _INSTALLED or finder is None:
        sys.path_hooks[:] = [h for h in sys.path_hooks if not _is_our_hook(h)]
    _forget_cached_finders()
