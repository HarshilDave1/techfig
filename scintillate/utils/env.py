"""Environment access for the engine's tunables.

The variables were renamed together with the package: read
``SCINTILLATE_<NAME>`` first, then fall back to the pre-rename
``TECHFIG_<NAME>`` value with a :class:`DeprecationWarning`.  The legacy prefix
is scheduled for removal together with the ``techfig`` shim package.
"""

from __future__ import annotations

import os
import warnings
from typing import Optional, overload

PREFIX = "SCINTILLATE_"
LEGACY_PREFIX = "TECHFIG_"


def var_name(name: str) -> str:
    """Return the canonical variable name for a bare setting name."""
    return PREFIX + name.upper()


def legacy_var_name(name: str) -> str:
    """Return the pre-rename variable name for a bare setting name."""
    return LEGACY_PREFIX + name.upper()


@overload
def get_env(name: str) -> Optional[str]: ...


@overload
def get_env(name: str, default: str) -> str: ...


def get_env(name: str, default: Optional[str] = None) -> Optional[str]:
    """Read ``SCINTILLATE_<name>``, falling back to ``TECHFIG_<name>``.

    *name* is the part after the prefix, e.g. ``"ROUTE_POLICY"``.  The legacy
    name is honoured for one release so existing deployments keep working; it
    emits a :class:`DeprecationWarning` naming the replacement.
    """
    value = os.environ.get(var_name(name))
    if value is not None:
        return value
    legacy = os.environ.get(legacy_var_name(name))
    if legacy is not None:
        warnings.warn(
            f"{legacy_var_name(name)} is deprecated; set {var_name(name)} instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return legacy
    return default
