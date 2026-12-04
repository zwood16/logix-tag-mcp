from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

import anyio
import pytest
from conftest import FakeDriver, make_tag
from pycomm3 import CommError

from logix_tag_mcp import create_server
from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.writes import coerce, write_tag

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from mcp.types import Tool

STRING_TYPE = {
    "name": "STRING",
    "string": 10,
    "attributes": ["LEN", "DATA"],
    "internal_tags": {
        "LEN": {"tag_type": "atomic", "data_type_name": "DINT", "array": 0},
        "DATA": {"tag_type": "atomic", "data_type_name": "SINT", "array": 10},
    },
}


class WriteDriver(FakeDriver):
    def __init__(self, host: str = "fake") -> None:
        super().__init__(host)
        extra = [
            make_tag("Setpoint", "INT"),
            make_tag("Label", "STRING", tag_type="struct") | {"data_type": STRING_TYPE},
            make_tag("Locked", "DINT", access="Read Only"),
            make_tag("Program:MainProgram.Count", "DINT"),
        ]
        self.tags.update({t["tag_name"]: t for t in extra})
        self.values.update(
            {
                "Setpoint": 20,
                "Label": "old",
                "Locked": 5,
                "Program:MainProgram.Count": 3,
            }
        )


@pytest.fixture
def drivers() -> list[FakeDriver]:
    return []


@pytest.fixture
def make(tmp_path: Path, drivers: list[FakeDriver]) -> Callable[..., ConnectionManager]:
    def _make(**cfg: object) -> ConnectionManager:
        cfg.setdefault("enable_writes", True)
        cfg.setdefault("log_dir", str(tmp_path / "logs"))
        config = Config(**cfg)

        def factory(host: str, timeout: float) -> WriteDriver:
            d = WriteDriver(host)
            drivers.append(d)
            return d

        return ConnectionManager(config, driver_factory=factory)

    return _make


@pytest.fixture
def wm(make: Callable[..., ConnectionManager]) -> ConnectionManager:
    return make()


def audit(manager: ConnectionManager) -> list[dict[str, object]]:
    path = f"{manager.config.log_dir}/writes.jsonl"
    with open(path) as fh:
        return [json.loads(line) for line in fh]


def test_registration(tmp_path: Path) -> None:
    def names(config: Config) -> dict[str, Tool]:
        tools = anyio.run(create_server(config).list_tools)
        return {t.name: t for t in tools}

    assert "write_tag" not in names(Config())
    tool = names(Config(enable_writes=True))["write_tag"]
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.idempotent_hint is False
    assert "manager" not in tool.input_schema["properties"]
    assert "host" in tool.input_schema["required"]
    assert tool.description.startswith("WARNING")


def test_instructions_reflect_writes() -> None:
    from logix_tag_mcp import INSTRUCTIONS

    assert "Writes are disabled" in INSTRUCTIONS
    server = create_server(Config(enable_writes=True))
    assert "Writes are ENABLED" in server.instructions


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("TRUE", True),
        (" false ", False),
        ("1", True),
        ("0", False),
    ],
)
def test_coerce_bool(value: object, expected: object) -> None:
    assert coerce(value, "BOOL") is expected


@pytest.mark.parametrize("value", [2, -1, "yes", 1.5, None, [1]])
def test_coerce_bool_rejects(value: object) -> None:
    with pytest.raises(LogixTagError):
        coerce(value, "BOOL")


@pytest.mark.parametrize(
    ("dtype", "low", "high"),
    [
        ("SINT", -128, 127),
        ("INT", -32768, 32767),
        ("DINT", -(2**31), 2**31 - 1),
        ("LINT", -(2**63), 2**63 - 1),
        ("USINT", 0, 255),
        ("UINT", 0, 65535),
        ("UDINT", 0, 2**32 - 1),
        ("ULINT", 0, 2**64 - 1),
    ],
)
def test_coerce_int_ranges(dtype: str, low: int, high: int) -> None:
    assert coerce(low, dtype) == low and coerce(high, dtype) == high
    with pytest.raises(LogixTagError, match="out of range"):
        coerce(low - 1, dtype)
    with pytest.raises(LogixTagError, match="out of range"):
        coerce(high + 1, dtype)


def test_coerce_int_forms() -> None:
    assert coerce(5.0, "DINT") == 5 and isinstance(coerce(5.0, "DINT"), int)
    assert coerce("42", "INT") == 42
    assert coerce("7.0", "INT") == 7
    for bad in (5.5, True, "abc", float("nan"), float("inf"), None, "5.5", [1]):
        with pytest.raises(LogixTagError):
            coerce(bad, "DINT")


def test_coerce_real() -> None:
    assert coerce(3, "REAL") == 3.0
    assert coerce("1.25", "LREAL") == 1.25
    assert coerce(1e300, "LREAL") == 1e300
    assert coerce(3.4028235e38, "REAL") == 3.4028235e38
    for bad in (float("nan"), float("inf"), -math.inf, 3.5e38, True, "x", None):
        with pytest.raises(LogixTagError):
            coerce(bad, "REAL")
    with pytest.raises(LogixTagError):
        coerce(float("nan"), "LREAL")


def test_coerce_string_and_others() -> None:
    assert coerce("abc", "STRING", 10) == "abc"
    assert coerce("a" * 10, "STRING", 10)
    with pytest.raises(LogixTagError, match="exceeds the maximum 10"):
        coerce("a" * 11, "STRING", 10)
    with pytest.raises(LogixTagError, match="must be a string"):
        coerce(5, "STRING", 10)
    with pytest.raises(LogixTagError, match="ISO-8859-1"):
        coerce("中", "STRING", 10)
    for dtype in ("DWORD", "TIMER", "WEIRD"):
        with pytest.raises(LogixTagError, match="not supported"):
            coerce(1, dtype)


def test_success_path(wm: ConnectionManager, drivers: list[FakeDriver]) -> None:
    out = write_tag(wm, "10.0.0.1", "Setpoint", 21, expected_current=20)
    assert out == {
        "tag": "Setpoint",
        "data_type": "INT",
        "old": 20,
        "requested": 21,
        "readback": 21,
        "outcome": "written",
    }
    assert drivers[0].writes == [("Setpoint", 21)]
    (line,) = audit(wm)
    assert line["outcome"] == "written" and line["old"] == 20
    assert line["requested"] == 21 and line["readback"] == 21
    assert line["host"] == "10.0.0.1" and line["resolved"] == "Setpoint"
    assert line["t"].count(":") >= 2 and line["error"] is None


def test_program_name_and_string_and_bool(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = write_tag(wm, "10.0.0.1", "Count", "9", program="mainprogram")
    assert (
        out["resolved"] == "Program:MainProgram.Count" and out["outcome"] == "written"
    )
    assert out["requested"] == 9
    assert write_tag(wm, "10.0.0.1", "Label", "new")["outcome"] == "written"
    assert write_tag(wm, "10.0.0.1", "Motor1_Run", "true")["requested"] is True
    assert [w[0] for w in drivers[0].writes] == [
        "Program:MainProgram.Count",
        "Label",
        "Motor1_Run",
    ]


def test_refuse_validation_cases(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    cases = {
        "Recipe1": "struct",
        "Parts": "array",
        "Parts{3}": "unknown tag or unsupported",
        "Nope": "unknown tag",
        "Locked": "Read Only",
    }
    for tag, text in cases.items():
        out = write_tag(wm, "10.0.0.1", tag, 1)
        assert out["outcome"] == "refused_validation", tag
        assert text in out["error"], (tag, out["error"])
    out = write_tag(wm, "10.0.0.1", "Setpoint", 100000)
    assert out["outcome"] == "refused_validation" and "out of range" in out["error"]
    out = write_tag(wm, "10.0.0.1", "Setpoint", 5, expected_current="abc")
    assert out["outcome"] == "refused_validation"
    assert all(not d.writes for d in drivers)
    assert len(audit(wm)) == len(cases) + 2


def test_allowlist(
    make: Callable[..., ConnectionManager], drivers: list[FakeDriver]
) -> None:
    mgr = make(write_allowlist=("setpoint", "Program:MainProgram.*"))
    assert write_tag(mgr, "10.0.0.1", "Setpoint", 21)["outcome"] == "written"
    assert (
        write_tag(mgr, "10.0.0.1", "Count", 1, program="MainProgram")["outcome"]
        == "written"
    )
    out = write_tag(mgr, "10.0.0.1", "Shared", 5)
    assert out["outcome"] == "refused_validation"
    assert "allowlist" in out["error"] and "setpoint" in out["error"]
    assert [w[0] for w in drivers[0].writes] == [
        "Setpoint",
        "Program:MainProgram.Count",
    ]


def test_expected_current_mismatch(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = write_tag(wm, "10.0.0.1", "Setpoint", 30, expected_current=19)
    assert out["outcome"] == "refused_expected_mismatch"
    assert out["old"] == 20 and "nothing was written" in out["error"]
    assert not drivers[0].writes
    assert audit(wm)[-1]["outcome"] == "refused_expected_mismatch"


def test_expected_current_float_tolerance(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    assert (
        write_tag(wm, "10.0.0.1", "Conveyor_Speed", 2.0, expected_current=1.5000001)[
            "outcome"
        ]
        == "written"
    )
    out = write_tag(wm, "10.0.0.1", "Conveyor_Speed", 3.0, expected_current=2.1)
    assert out["outcome"] == "refused_expected_mismatch"
    assert len(drivers[0].writes) == 1


def test_expected_current_falsy_is_checked(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = write_tag(wm, "10.0.0.1", "Motor1_Run", False, expected_current=False)
    assert out["outcome"] == "refused_expected_mismatch"  # current is True
    assert not drivers[0].writes


def test_readback_differs(wm: ConnectionManager, drivers: list[FakeDriver]) -> None:
    wm.run("10.0.0.1", lambda d: d.overwrite.update(Setpoint=20))
    out = write_tag(wm, "10.0.0.1", "Setpoint", 25)
    assert out["outcome"] == "written_readback_differs"
    assert out["readback"] == 20 and "overwriting" in out["note"]
    assert audit(wm)[-1]["outcome"] == "written_readback_differs"


def test_write_error(wm: ConnectionManager, drivers: list[FakeDriver]) -> None:
    wm.run("10.0.0.1", lambda d: d.write_errors.update(Setpoint="Permission denied"))
    out = write_tag(wm, "10.0.0.1", "Setpoint", 25)
    assert out["outcome"] == "write_failed" and out["error"] == "Permission denied"
    line = audit(wm)[-1]
    assert line["outcome"] == "write_failed" and line["error"] == "Permission denied"


def test_request_error_during_write_is_write_failed(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    from pycomm3 import RequestError

    wm.run("10.0.0.1", lambda d: d.write_raises.append(RequestError("bad request")))
    out = write_tag(wm, "10.0.0.1", "Setpoint", 25)
    assert out["outcome"] == "write_failed" and "bad request" in out["error"]
    assert audit(wm)[-1]["outcome"] == "write_failed"


def test_comm_error_during_write_is_not_retried(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    wm.run("10.0.0.1", lambda d: d.write_raises.append(CommError("link lost")))
    out = write_tag(wm, "10.0.0.1", "Setpoint", 25)
    assert out["outcome"] == "comm_error" and "may or may not" in out["note"]
    assert "10.0.0.1" in out["error"]
    assert len(drivers) == 1 and drivers[0].writes == [("Setpoint", 25)]
    assert audit(wm)[-1]["outcome"] == "comm_error"
    # the dropped connection is re-established for the next call
    assert write_tag(wm, "10.0.0.1", "Setpoint", 26)["outcome"] == "written"
    assert len(drivers) == 2


def test_pre_read_error_is_write_failed(
    wm: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    wm.run("10.0.0.1", lambda d: d.errors.update(Setpoint="Path error"))
    out = write_tag(wm, "10.0.0.1", "Setpoint", 25)
    assert out["outcome"] == "write_failed" and "Pre-read failed" in out["error"]
    assert not drivers[0].writes


def test_blank_host_raises_and_is_audited(
    make: Callable[..., ConnectionManager],
) -> None:
    mgr = make()
    with pytest.raises(LogixTagError, match="No controller host"):
        write_tag(mgr, "  ", "Setpoint", 1)
    assert audit(mgr)[-1]["outcome"] == "comm_error"


def test_audit_failure_is_surfaced(
    make: Callable[..., ConnectionManager], drivers: list[FakeDriver], tmp_path: Path
) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    mgr = make(log_dir=str(blocker / "logs"))
    out = write_tag(mgr, "10.0.0.1", "Setpoint", 21)
    assert out["outcome"] == "written" and out["readback"] == 21
    assert "audit_error" in out
    assert drivers[0].writes == [("Setpoint", 21)]
