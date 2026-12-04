"""Compatibility import for :mod:`frontierease.acp_runtime`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.acp_runtime")

_sys.modules[__name__] = _module
