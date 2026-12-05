"""Patch and read names that the API layer imports into its service modules.

The API used to be one module, so a test could replace a dependency for every
route by patching that module. The routes now live in one package per service;
``patch_api`` replaces a name in every API module that holds it, which keeps
that reach, and ``api_attr`` reads the current value.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType
from typing import Any

import pytest

import sixsentences_server.api as api_package


def _api_modules() -> list[ModuleType]:
    modules = [api_package]
    for info in pkgutil.walk_packages(api_package.__path__, prefix=f"{api_package.__name__}."):
        modules.append(importlib.import_module(info.name))
    return modules


def patch_api(
    monkeypatch: pytest.MonkeyPatch, name: str, value: Any, *, raising: bool = True
) -> None:
    """Replace ``name`` in every API module that defines or imports it."""
    patched = 0
    for module in _api_modules():
        if name in vars(module):
            monkeypatch.setattr(module, name, value)
            patched += 1
    if raising and not patched:
        raise AttributeError(f"no API module holds {name!r}")


def api_attr(name: str) -> Any:
    """Return ``name`` from the API module that defines it."""
    holders = [module for module in _api_modules() if name in vars(module)]
    if not holders:
        raise AttributeError(f"no API module holds {name!r}")
    for module in holders:
        value = vars(module)[name]
        if getattr(value, "__module__", None) == module.__name__:
            return value
    return vars(holders[0])[name]
