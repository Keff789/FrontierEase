"""Compatibility import for :mod:`frontierease.mcp_server`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.mcp_server")

_sys.modules[__name__] = _module
