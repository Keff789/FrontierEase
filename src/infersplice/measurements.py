"""Compatibility import for :mod:`frontierease.measurements`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.measurements")

_sys.modules[__name__] = _module
