"""Compatibility import for :mod:`frontierease.monitoring`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.monitoring")

if __name__ == "__main__":
    raise SystemExit(_module.main())
else:
    _sys.modules[__name__] = _module
