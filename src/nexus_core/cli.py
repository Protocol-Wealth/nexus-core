# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Command-line entrypoint for nexus-core.

- ``nexus-core serve`` — the HTTP API used by the container image.
- ``nexus-core mcp`` — the MCP server over stdio, for local clients such as
  Claude Desktop.
"""

from __future__ import annotations

import argparse
import os

import uvicorn

from . import __version__
from .app import build_market_provider, create_app
from .app.mcp_mount import build_configured_server
from .data.macro import FredMacroData
from .engine.regime import RegimeEngine


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch to a run mode. Returns a process exit code."""
    parser = argparse.ArgumentParser(
        prog="nexus-core",
        description="Open regime-adaptive financial analysis engine.",
    )
    parser.add_argument("--version", action="version", version=f"nexus-core {__version__}")
    subparsers = parser.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="Run the HTTP API")
    serve_parser.add_argument(
        "--host", default=os.environ.get("HOST", "0.0.0.0"), help="Bind address"
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8080")),
        help="Bind port (Cloud Run supplies PORT)",
    )

    subparsers.add_parser("mcp", help="Run the MCP server over stdio (for Claude Desktop)")

    subparsers.add_parser(
        "snapshot", help="Run the daily benchmark-price snapshot job (Cloud Run Job)"
    )

    args = parser.parse_args(argv)

    if args.command == "serve":
        _serve_http(args.host, args.port)
        return 0
    if args.command == "mcp":
        _serve_mcp_stdio()
        return 0
    if args.command == "snapshot":
        from .jobs.daily_snapshot import run as run_snapshot_job

        return run_snapshot_job()

    parser.print_help()
    return 1


def _serve_http(host: str, port: int) -> None:
    uvicorn.run(
        create_app(),
        host=host,
        port=port,
        # The platform front end terminates TLS and forwards the scheme so redirects
        # keep HTTPS. Trust all peers only because the deployed service is reachable
        # solely through that front end.
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


def _serve_mcp_stdio() -> None:
    market = build_market_provider()
    macro = FredMacroData()
    engine = RegimeEngine(market_data=market, macro_data=macro)
    build_configured_server(engine, market, macro).run()


if __name__ == "__main__":
    raise SystemExit(main())
