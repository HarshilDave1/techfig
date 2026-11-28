"""Deprecated alias package: use :mod:`scintillate` instead.

``techfig`` was renamed to ``scintillate``.  Importing this package emits a
:class:`DeprecationWarning` and re-exports the real module.  ``import
techfig.engines.figures`` resolves to the *same module object* as
``scintillate.engines.figures`` (not a copy), so monkeypatching or module-level
state stays consistent no matter which name a caller uses.

Removal plan: this shim ships with the first release under the new name and is
removed no earlier than the following minor release.  Nothing new should
import ``techfig``; see the "Migrating from techfig" section of README.md.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import pathlib
import sys
import warnings

import scintillate as _scintillate

__version__ = _scintillate.__version__

#: Only the version is re-exported intentionally; everything else reaches callers
#: through the alias finder below, so ``from techfig import *`` stays clean.
__all__ = ["__version__"]

_DEPRECATED = "techfig"
_TARGET = "scintillate"

_WARNING = (
    "The 'techfig' package has been renamed to 'scintillate'. Import "
    "'scintillate' instead: the 'techfig' alias is deprecated and will be "
    "removed in a future release."
)

#: (module, __name__, __spec__, __loader__, __package__) saved before the
#: import system rewrites the aliased module's attributes for the legacy name.
_SAVED: dict[int, tuple] = {}


def _target_name(name: str) -> str:
    return _TARGET + name[len(_DEPRECATED) :]


def _owns(fullname: str) -> bool:
    """True when the shim package itself ships a module for ``fullname``."""
    rest = fullname[len(_DEPRECATED) :].lstrip(".")
    if not rest:
        return True
    path = pathlib.Path(__file__).parent.joinpath(*rest.split("."))
    return path.with_suffix(".py").is_file() or path.is_dir()


class _AliasLoader(importlib.abc.Loader):
    """Hand back the already-imported ``scintillate`` module object."""

    def create_module(self, spec):  # noqa: D102 - importlib protocol
        module = importlib.import_module(_target_name(spec.name))
        _SAVED[id(module)] = (
            module.__name__,
            getattr(module, "__spec__", None),
            getattr(module, "__loader__", None),
            getattr(module, "__package__", None),
            getattr(module, "__file__", None),
        )
        return module

    def exec_module(self, module):  # noqa: D102 - importlib protocol
        saved = _SAVED.pop(id(module), None)
        # The import machinery just stamped the *legacy* name onto the real
        # module object; put its own identity back before anyone looks at it.
        if saved is not None:
            name, spec, loader, package, file = saved
            module.__name__ = name
            module.__package__ = package
            module.__file__ = file
            if spec is not None:
                module.__spec__ = spec
            if loader is not None:
                module.__loader__ = loader


class _AliasFinder(importlib.abc.MetaPathFinder):
    """Map every ``techfig.*`` import onto the ``scintillate.*`` module."""

    def find_spec(self, fullname, path=None, target=None):  # noqa: D102
        if fullname != _DEPRECATED and not fullname.startswith(_DEPRECATED + "."):
            return None
        # Never shadow a module that really lives in this package: the legacy
        # CLI shim (techfig.cli) must stay a real file so ``python -m`` can
        # run it.
        if _owns(fullname):
            return None
        return importlib.machinery.ModuleSpec(fullname, _AliasLoader(), is_package=False)


if not any(isinstance(finder, _AliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _AliasFinder())

# Re-export the package's public surface so ``techfig.__version__`` and friends
# resolve without a second hop.
globals().update(
    {name: value for name, value in vars(_scintillate).items() if not name.startswith("__")}
)

warnings.warn(_WARNING, DeprecationWarning, stacklevel=2)
