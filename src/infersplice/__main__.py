"""Compatibility entry point for the former InferSplice command."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.__main__")

if __name__ == "__main__":
    _module.main()
else:
    _sys.modules[__name__] = _module
