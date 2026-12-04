"""Compatibility import for :mod:`frontierease.cli_diagnostics`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.cli_diagnostics")

_sys.modules[__name__] = _module
