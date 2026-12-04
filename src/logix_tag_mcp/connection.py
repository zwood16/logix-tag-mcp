"""Per-host cache of pycomm3 LogixDriver connections."""

from __future__ import annotations

import contextlib
import logging
import sys
import threading
from collections.abc import Callable
from typing import TypeVar

from pycomm3 import CommError, LogixDriver, PycommError

from logix_tag_mcp.config import Config

T = TypeVar("T")

DriverFactory = Callable[[str, float], LogixDriver]

# pycomm3 never writes to stdout by itself (NullHandler); keep anything it logs on
# stderr so the stdio MCP transport stays clean. It logs a full traceback at ERROR for
# every unknown tag, and the tools already return those errors, so only CRITICAL.
_pycomm3_log = logging.getLogger("pycomm3")
if not any(
    isinstance(h, logging.StreamHandler) and not isinstance(h, logging.NullHandler)
    for h in _pycomm3_log.handlers
):
    _stderr_handler = logging.StreamHandler(sys.stderr)
    _stderr_handler.setLevel(logging.CRITICAL)
    _pycomm3_log.addHandler(_stderr_handler)
_pycomm3_log.setLevel(logging.CRITICAL)


class LogixTagError(Exception):
    """A problem the agent should see (bad host, connection failure, bad input)."""


def default_driver_factory(host: str, timeout: float) -> LogixDriver:
    """Create an unopened LogixDriver.

    Args:
        host: Controller address, optionally with a ``/slot`` route.
        timeout: Socket timeout in seconds.

    Returns:
        The new driver.
    """
    driver = LogixDriver(host)
    driver.socket_timeout = timeout
    return driver


class _Entry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.driver: LogixDriver | None = None


class ConnectionManager:
    """Caches one driver per host string; every driver call is serialized by a lock."""

    def __init__(
        self, config: Config, driver_factory: DriverFactory = default_driver_factory
    ) -> None:
        """Create a manager with no open connections.

        Args:
            config: Server settings.
            driver_factory: Callable building a driver from host and timeout.
        """
        self.config = config
        self._factory = driver_factory
        self._entries: dict[str, _Entry] = {}
        self._entries_lock = threading.Lock()

    def resolve_host(self, host: str | None) -> str:
        """Return the host to use: argument, else configured default, else error."""
        chosen = (host or "").strip() or self.config.host
        if not chosen:
            raise LogixTagError(
                "No controller host given. Pass `host` (e.g. '192.168.1.10' or "
                "'192.168.1.10/1' for a backplane slot) or set LOGIX_TAG_MCP_HOST."
            )
        allowed = self.config.allowed_hosts
        if allowed and chosen not in allowed:
            raise LogixTagError(
                f"Host {chosen!r} is not allowed. Allowed hosts: {', '.join(allowed)}."
            )
        return chosen

    def _entry(self, host: str) -> _Entry:
        with self._entries_lock:
            return self._entries.setdefault(host, _Entry())

    def _open(self, entry: _Entry, host: str) -> LogixDriver:
        if entry.driver is None:
            driver = self._factory(host, self.config.timeout)
            try:
                ok = driver.open()
            except CommError:
                _safe_close(driver)
                raise
            except PycommError as exc:
                # Reached something, but it didn't answer like a Logix controller
                # (e.g. wrong backplane slot in the route).
                _safe_close(driver)
                raise LogixTagError(
                    f"Connected to {host!r}, but it did not respond as a Logix "
                    f"controller ({exc}). Check the slot/route, e.g. "
                    f"'192.168.1.10/1' for slot 1."
                ) from exc
            except Exception:
                _safe_close(driver)
                raise
            if ok is False:
                _safe_close(driver)
                raise CommError("failed to open a connection")
            entry.driver = driver
        return entry.driver

    @staticmethod
    def _drop(entry: _Entry) -> None:
        if entry.driver is not None:
            _safe_close(entry.driver)
            entry.driver = None

    def run(
        self, host: str | None, fn: Callable[[LogixDriver], T], retry: bool = True
    ) -> T:
        """Run ``fn(driver)`` under the host lock.

        A cached connection that fails is dropped and retried once with a fresh one
        (it may just be stale). A fresh connection that fails is not retried, so an
        unreachable controller costs one timeout per call, not two. With
        ``retry=False`` a failure drops the driver and raises immediately, which is
        required for writes (the first attempt may have been applied).

        Args:
            host: Controller address, or None for the configured default.
            fn: Callable taking the driver.
            retry: Whether to retry once on a stale cached connection.

        Returns:
            Whatever ``fn`` returns.

        Raises:
            LogixTagError: On a bad host or a communication failure.
        """
        host = self.resolve_host(host)
        entry = self._entry(host)
        last: Exception | None = None
        with entry.lock:
            for _attempt in range(2):
                was_cached = entry.driver is not None
                try:
                    return fn(self._open(entry, host))
                except (CommError, OSError) as exc:
                    last = exc
                    self._drop(entry)
                    if not was_cached or not retry:
                        break
        raise LogixTagError(
            f"Communication with controller {host!r} failed: {last}. Check that the "
            f"controller is powered, reachable on the network and that the host/slot "
            f"is correct (timeout {self.config.timeout:g} s)."
        ) from last

    def refresh(self, host: str | None) -> int:
        """Re-upload the tag list and data types; returns the new tag count."""

        def _refresh(driver: LogixDriver) -> int:
            driver.get_tag_list(program="*")
            return len(driver.tags)

        return self.run(host, _refresh)

    def close_all(self) -> None:
        """Close and drop every cached connection."""
        with self._entries_lock:
            entries = list(self._entries.values())
        for entry in entries:
            with entry.lock:
                self._drop(entry)


def _safe_close(driver: LogixDriver) -> None:
    with contextlib.suppress(Exception):
        driver.close()
