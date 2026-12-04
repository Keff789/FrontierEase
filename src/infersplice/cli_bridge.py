"""Compatibility import for :mod:`frontierease.cli_bridge`."""

from importlib import import_module as _import_module
import sys as _sys

_module = _import_module("frontierease.cli_bridge")

if __name__ == "__main__":
    import asyncio

    raise SystemExit(asyncio.run(_module.main()))
else:
    _sys.modules[__name__] = _module
