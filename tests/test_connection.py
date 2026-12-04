from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pycomm3 import CommError

from logix_tag_mcp.connection import LogixTagError
from logix_tag_mcp.tools import read_tags, refresh_tag_list

if TYPE_CHECKING:
    from collections.abc import Callable

    from conftest import FakeDriver

    from logix_tag_mcp.connection import ConnectionManager


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_host(make_manager: Callable[..., ConnectionManager], blank: str) -> None:
    mgr = make_manager()
    with pytest.raises(LogixTagError, match="No controller host"):
        mgr.resolve_host(blank)


def test_explicit_host_is_stripped(
    make_manager: Callable[..., ConnectionManager],
) -> None:
    mgr = make_manager()
    assert mgr.resolve_host(" 10.0.0.9/1 ") == "10.0.0.9/1"


def test_allowlist(make_manager: Callable[..., ConnectionManager]) -> None:
    mgr = make_manager(allowed_hosts=("10.0.0.1", "10.0.0.2/1"))
    assert mgr.resolve_host("10.0.0.2/1") == "10.0.0.2/1"
    with pytest.raises(LogixTagError, match="not allowed"):
        mgr.resolve_host("10.0.0.3")


def test_driver_cached_per_host(
    make_manager: Callable[..., ConnectionManager], drivers: list[FakeDriver]
) -> None:
    mgr = make_manager()
    mgr.run("a", lambda d: d.host)
    mgr.run("a", lambda d: d.host)
    mgr.run("b", lambda d: d.host)
    assert [d.host for d in drivers] == ["a", "b"]


def test_reconnect_once_on_comm_error(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    manager.run("10.0.0.1", lambda d: None)
    drivers[0].fail_next.append(CommError("boom"))
    result = read_tags(manager, "10.0.0.1", ["Motor1_Run"])
    assert result[0]["value"] is True
    assert len(drivers) == 2
    assert drivers[0].closed == 1


def test_error_after_retry_includes_host(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    def always_fail(driver: FakeDriver) -> None:
        raise CommError("down")

    with pytest.raises(LogixTagError, match="10.0.0.1"):
        manager.run("10.0.0.1", always_fail)
    # A fresh connection that fails is not retried.
    assert len(drivers) == 1


def test_stale_cached_connection_retried_once(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    manager.run("10.0.0.1", lambda d: None)

    def always_fail(driver: FakeDriver) -> None:
        raise CommError("down")

    with pytest.raises(LogixTagError, match="reachable"):
        manager.run("10.0.0.1", always_fail)
    # Cached driver failed, one fresh retry also failed.
    assert len(drivers) == 2


def test_refresh(manager: ConnectionManager, drivers: list[FakeDriver]) -> None:
    out = refresh_tag_list(manager, "10.0.0.1")
    assert drivers[0].refreshed == 1
    assert out["tag_count"] == len(drivers[0].tags)


def test_open_response_error_becomes_clear_error() -> None:
    from pycomm3 import ResponseError

    from logix_tag_mcp.config import Config
    from logix_tag_mcp.connection import ConnectionManager

    class BadSlot:
        def open(self) -> None:
            raise ResponseError("failed to get the plc name")

        def close(self) -> None:
            pass

    mgr = ConnectionManager(Config(), driver_factory=lambda host, timeout: BadSlot())
    with pytest.raises(LogixTagError, match="slot"):
        mgr.run("10.0.0.1", lambda d: None)


def test_run_retry_false_does_not_retry(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    manager.run("10.0.0.1", lambda d: None)  # cache a driver
    calls = []

    def fail(driver: FakeDriver) -> None:
        calls.append(driver)
        raise CommError("lost")

    with pytest.raises(LogixTagError, match="10.0.0.1"):
        manager.run("10.0.0.1", fail, retry=False)
    assert len(calls) == 1
    assert len(drivers) == 1 and drivers[0].closed == 1  # dropped, not reopened
    manager.run("10.0.0.1", lambda d: None)
    assert len(drivers) == 2  # next call reconnects
