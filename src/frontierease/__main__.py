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
    import sys

    if sys.argv[1:3] in (["report", "quality"], ["report", "workers"], ["report", "timing"], ["report", "workflow"]):
        from .usage.evalreport import main as eval_report_main

        raise SystemExit(eval_report_main(sys.argv[2:]))
    if sys.argv[1:3] in (["usage", "record"], ["usage", "contract"], ["usage", "sync"]):
        from .usage.evalcli import main as evalcli_main

        raise SystemExit(evalcli_main(sys.argv[2:]))
    if sys.argv[1:3] == ["report", "savings"]:
        from .usage.savings import run_savings_cli

        raise SystemExit(run_savings_cli(sys.argv[3:]))
    if sys.argv[1:2] == ["report"]:
        from .usage.report import main as report_main

        raise SystemExit(report_main(sys.argv[2:]))
    if sys.argv[1:3] == ["usage", "bench"]:
        from .usage.bench import main as bench_main

        raise SystemExit(bench_main(sys.argv[3:]))
    if sys.argv[1:2] == ["usage"]:
        from .usage.collector import main as usage_main

        raise SystemExit(usage_main(sys.argv[2:]))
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
