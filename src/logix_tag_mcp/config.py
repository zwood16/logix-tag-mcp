"""Server configuration from environment variables and CLI flags."""

from __future__ import annotations

import os
from dataclasses import dataclass

HOST_ENV_VAR = "LOGIX_TAG_MCP_HOST"
TIMEOUT_ENV_VAR = "LOGIX_TAG_MCP_TIMEOUT"
ALLOWED_HOSTS_ENV_VAR = "LOGIX_TAG_MCP_ALLOWED_HOSTS"
ENABLE_WRITES_ENV_VAR = "LOGIX_TAG_MCP_ENABLE_WRITES"
WRITE_ALLOWLIST_ENV_VAR = "LOGIX_TAG_MCP_WRITE_ALLOWLIST"
LOG_DIR_ENV_VAR = "LOGIX_TAG_MCP_LOG_DIR"

DEFAULT_TIMEOUT = 5.0
DEFAULT_LOG_DIR = "./logix-tag-mcp-logs"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def env_flag(name: str) -> bool:
    """Return whether an environment variable is set to a truthy value.

    Args:
        name: Environment variable name.

    Returns:
        True if the value is 1, true, yes or on (case-insensitive).
    """
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def split_list(value: str | None) -> tuple[str, ...]:
    """Split a comma-separated string into stripped, non-empty items."""
    if not value:
        return ()
    return tuple(item.strip() for item in value.split(",") if item.strip())


def env_timeout() -> float:
    """Read the socket timeout from the environment.

    Returns:
        Seconds from the timeout variable, or the default if unset or empty.

    Raises:
        ValueError: If the variable is set but not a number.
    """
    raw = os.environ.get(TIMEOUT_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(
            f"{TIMEOUT_ENV_VAR} must be a number of seconds, got {raw!r}"
        ) from exc


@dataclass(frozen=True)
class Config:
    """Resolved server settings."""

    host: str | None = None
    timeout: float = DEFAULT_TIMEOUT
    allowed_hosts: tuple[str, ...] = ()
    enable_writes: bool = False
    write_allowlist: tuple[str, ...] = ()
    log_dir: str = DEFAULT_LOG_DIR
