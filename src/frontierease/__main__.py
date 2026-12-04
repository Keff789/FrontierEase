"""Start the local MCP server. Configuration belongs to the operator."""

import argparse
import asyncio
import logging
import os
from pathlib import Path

from .config import AppConfig, load_config
from .errors import BackendError
from .mcp_server import serve
from .service import Service
from .telemetry import TelemetryStore


def main() -> None:
    parser = argparse.ArgumentParser(description="FrontierEase local stdio MCP server")
    parser.add_argument(
        "--config", type=Path, default=os.environ.get("FRONTIEREASE_CONFIG", os.environ.get("INFERSPLICE_CONFIG"))
    )
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.exit(2, "FrontierEase requires an unprivileged user.\n")
    logging.basicConfig(level=logging.WARNING)
    try:
        config = load_config(args.config) if args.config else AppConfig()
        asyncio.run(serve(Service(config, TelemetryStore())))
    except BackendError as exc:
        parser.exit(2, f"FrontierEase: {exc.code}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
