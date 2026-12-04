"""MCP server that reads live tag values from Logix controllers."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING

from logix_tag_mcp.config import (
    ALLOWED_HOSTS_ENV_VAR,
    DEFAULT_LOG_DIR,
    ENABLE_WRITES_ENV_VAR,
    HOST_ENV_VAR,
    LOG_DIR_ENV_VAR,
    TIMEOUT_ENV_VAR,
    WRITE_ALLOWLIST_ENV_VAR,
    Config,
    env_flag,
    env_timeout,
    split_list,
)

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from logix_tag_mcp.logger import LoggerRegistry

SERVER_NAME = "logix-tag-mcp"

INSTRUCTIONS = """\
Reads live tag values from running Rockwell Logix controllers (ControlLogix,
CompactLogix, GuardLogix) over EtherNet/IP. Pairs with l5x-mcp: read the code there,
check live values here. Tools take an optional `host` (default from configuration);
use '10.0.0.5/1' to route to a backplane slot.

l5x-mcp shows program tags and routine operands as bare names plus a program. Pass
those bare names to read_tags together with `program` and they are resolved to the
online name (Program:NAME.tag). list_tags returns full names usable directly.

Workflow: controller_info -> list_tags (filter/program) -> read_tags. get_data_type
lists a type's members; read_struct expands AOI/axis/module structs that the
controller refuses to read whole (read_tags falls back to this automatically). Run
refresh_tag_list after a download or online edit.

sample_tags captures changes for a few seconds. start_logger records tags to a JSONL
file in the background (stop_logger, list_loggers); analyze with
get_logger_summary rather than raw get_logger_data, and use export_logger_csv for a
human-readable CSV. Writes are disabled unless the
server is started with writes enabled.
"""


WRITES_ENABLED_NOTE = (
    "Writes are ENABLED: write_tag changes live equipment (single atomic values "
    "only). Use it only when the user explicitly asks, read first and pass "
    "expected_current. Every attempt is audited in writes.jsonl."
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line flags, with environment variables as defaults.

    Args:
        argv: Argument list; None means ``sys.argv[1:]``.

    Returns:
        The parsed namespace.
    """
    parser = argparse.ArgumentParser(
        prog="logix-tag-mcp",
        description="MCP server for reading live tags from Logix controllers.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get(HOST_ENV_VAR) or None,
        help=(
            "Default controller address, e.g. 10.0.0.5 or 10.0.0.5/1 (slot). "
            f"Defaults to {HOST_ENV_VAR}."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=env_timeout(),
        help=f"Socket timeout in seconds. Defaults to {TIMEOUT_ENV_VAR} or 5.",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=os.environ.get(ALLOWED_HOSTS_ENV_VAR) or None,
        help=(
            "Comma-separated hosts the server may connect to; others are refused. "
            f"Defaults to {ALLOWED_HOSTS_ENV_VAR}."
        ),
    )
    parser.add_argument(
        "--enable-writes",
        action="store_true",
        default=env_flag(ENABLE_WRITES_ENV_VAR),
        help=(
            "Enable write tools (off by default). "
            f"Defaults to truthy {ENABLE_WRITES_ENV_VAR} (1/true/yes/on)."
        ),
    )
    parser.add_argument(
        "--write-allowlist",
        default=os.environ.get(WRITE_ALLOWLIST_ENV_VAR) or None,
        help=(
            "Comma-separated glob patterns limiting writable tags. "
            f"Defaults to {WRITE_ALLOWLIST_ENV_VAR}."
        ),
    )
    parser.add_argument(
        "--log-dir",
        default=os.environ.get(LOG_DIR_ENV_VAR) or DEFAULT_LOG_DIR,
        help=(
            f"Directory for logger output. Defaults to {LOG_DIR_ENV_VAR} "
            f"or {DEFAULT_LOG_DIR}."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=["stdio"],
        default="stdio",
        help="MCP transport (default: stdio).",
    )
    return parser.parse_args(argv)


def config_from_args(args: argparse.Namespace) -> Config:
    """Build a Config from parsed command-line arguments.

    Args:
        args: Namespace returned by ``parse_args``.

    Returns:
        The resolved configuration.
    """
    return Config(
        host=args.host,
        timeout=args.timeout,
        allowed_hosts=split_list(args.allowed_hosts),
        enable_writes=args.enable_writes,
        write_allowlist=split_list(args.write_allowlist),
        log_dir=args.log_dir,
    )


def create_server(config: Config, registry: LoggerRegistry | None = None) -> MCPServer:
    """Build the MCP server with tools registered.

    Args:
        config: Resolved server settings.
        registry: Logger registry for the logger tools, if any.

    Returns:
        The configured MCP server.
    """
    from mcp.server.mcpserver import MCPServer

    from logix_tag_mcp.connection import ConnectionManager
    from logix_tag_mcp.tools import register_tools

    manager = ConnectionManager(config)
    instructions = INSTRUCTIONS
    if config.enable_writes:
        instructions = instructions.replace(
            "Writes are disabled unless the\nserver is started with writes enabled.",
            WRITES_ENABLED_NOTE,
        )
    server = MCPServer(name=SERVER_NAME, instructions=instructions)
    register_tools(server, manager, config, registry)
    return server


def main(argv: Sequence[str] | None = None) -> None:
    """Run the server until it exits, then stop all background loggers.

    Args:
        argv: Argument list; None means ``sys.argv[1:]``.
    """
    args = parse_args(argv)
    from logix_tag_mcp.logger import LoggerRegistry

    config = config_from_args(args)
    if config.enable_writes:
        allowlist = ", ".join(config.write_allowlist) or "no allowlist"
        print(
            f"logix-tag-mcp: WRITES ENABLED (write_tag changes live equipment); "
            f"write allowlist: {allowlist}",
            file=sys.stderr,
            flush=True,
        )
    registry = LoggerRegistry(config)
    try:
        create_server(config, registry).run(transport=args.transport)
    finally:
        registry.stop_all("shutdown")
