from __future__ import annotations

import csv
import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from conftest import FakeDriver
from pycomm3 import CommError

from logix_tag_mcp import logger as logger_mod
from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.logger import Clock, Logger, LoggerRegistry, read_log
from logix_tag_mcp.tools import (
    export_logger_csv,
    get_logger_data,
    get_logger_summary,
    list_loggers,
    sample_tags,
    start_logger,
    stop_logger,
)

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable
    from pathlib import Path

    from pycomm3 import Tag


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.base = datetime(2026, 1, 1, 12, 0, 0)

    def now(self) -> float:
        return self.t

    def wall(self) -> datetime:
        return self.base + timedelta(seconds=self.t)

    def wait(self, event: threading.Event, dt: float) -> bool:
        if event.is_set():
            return True
        self.t += dt
        return event.is_set()

    def clock(self) -> Clock:
        return Clock(now=self.now, wall=self.wall, wait=self.wait)


class Script:
    """Shared across reconnects. Cycle c is 0 for the first sampling read."""

    def __init__(self, hook: Callable[[int, FakeDriver], None] | None = None) -> None:
        self.n = 0
        self.hook = hook


class ScriptedDriver(FakeDriver):
    def __init__(self, host: str, script: Script) -> None:
        super().__init__(host)
        self.script = script

    def read(self, *names: str) -> Tag | list[Tag]:
        self.script.n += 1
        if self.script.hook:
            self.script.hook(self.script.n - 2, self)  # validation read is c=-1
        return super().read(*names)


class Env:
    clock: FakeClock
    script: Script
    config: Config
    make_manager: Callable[[], ConnectionManager]
    registry: LoggerRegistry


@pytest.fixture
def env(tmp_path: Path) -> Env:
    clock = FakeClock()
    script = Script()
    config = Config(log_dir=str(tmp_path / "logs"))

    def factory(host: str, timeout: float) -> ScriptedDriver:
        return ScriptedDriver(host, script)

    def make_manager() -> ConnectionManager:
        return ConnectionManager(config, driver_factory=factory)

    e = Env()
    e.clock, e.script, e.config, e.make_manager = clock, script, config, make_manager
    e.registry = LoggerRegistry(
        config, manager_factory=make_manager, clock=clock.clock(), threaded=False
    )
    return e


def run_logger(
    env: Env, tags: list[str], **kw: object
) -> tuple[dict[str, Any], Logger, list[dict[str, Any]]]:
    kw.setdefault("max_samples", 6)
    out = start_logger(env.registry, "10.0.0.1", tags, interval_ms=100, **kw)
    lg = env.registry.get(out["id"])
    lg.run()
    return out, lg, read_log(lg.path)


def rows_of(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [ln for ln in lines if "v" in ln]


def stepped(c: int, d: FakeDriver) -> None:
    d.values["Shared"] = c // 2
    d.values["Motor1_Run"] = c >= 3
    d.values["Parts"] = [c] * 10


def test_on_change_vs_every_sample(env: Env) -> None:
    env.script.hook = stepped
    tags = ["Shared", "Motor1_Run"]
    _, _, lines = run_logger(env, tags)
    rows = rows_of(lines)
    assert rows[0]["v"] == {"Shared": 0, "Motor1_Run": False}
    assert [r["v"] for r in rows[1:]] == [
        {"Shared": 1},
        {"Motor1_Run": True},
        {"Shared": 2},
    ]
    assert [r["s"] for r in rows] == [0.0, 0.2, 0.3, 0.4]
    _, _, lines = run_logger(env, tags, mode="every_sample")
    rows = rows_of(lines)
    assert len(rows) == 6 and all(set(r["v"]) == set(tags) for r in rows)


def test_file_format(env: Env) -> None:
    env.script.hook = stepped
    out, lg, lines = run_logger(env, ["Shared"], name="My Run/1")
    assert out["id"] == "log1" and out["file"].endswith("_My_Run_1.jsonl")
    header = lines[0]
    assert header["type"] == "header" and header["version"] == 1
    assert header["tags"] == {"Shared": "Shared"} and header["id"] == "log1"
    assert header["mode"] == "on_change" and header["interval_ms"] == 100
    assert lines[1]["t"].startswith("2026-01-01T12:00:00.000")
    footer = lines[-1]
    assert footer["type"] == "stopped" and footer["reason"] == "max_samples"
    assert footer["samples"] == 6 and footer["rows"] == 3
    assert lg.status == "stopped" and len(lg.recent) == len(lines)


def test_given_names_vs_resolved(env: Env) -> None:
    env.script.hook = stepped
    out, _, lines = run_logger(env, ["Timer1"], program="MainProgram")
    assert out["tags"] == {"Timer1": "Program:MainProgram.Timer1"}
    assert "Timer1" in rows_of(lines)[0]["v"]


def test_deadband(env: Env) -> None:
    seq = [1.0, 1.05, 1.2, 1.25, 1.5, 1.5]
    env.script.hook = lambda c, d: d.values.update(Conveyor_Speed=seq[max(c, 0)])
    _, _, lines = run_logger(env, ["Conveyor_Speed"], deadband=0.1)
    assert [r["v"]["Conveyor_Speed"] for r in rows_of(lines)] == [1.0, 1.2, 1.5]


def test_rejected_tags(env: Env) -> None:
    out = start_logger(env.registry, "10.0.0.1", ["Shared", "Motor1", "Nope"])
    assert out["tags"] == {"Shared": "Shared"}
    assert {r["tag"] for r in out["rejected"]} == {"Motor1", "Nope"}
    with pytest.raises(LogixTagError, match="None of the tags"):
        start_logger(env.registry, "10.0.0.1", ["Nope"])
    with pytest.raises(LogixTagError, match="non-empty"):
        start_logger(env.registry, "10.0.0.1", [])


def test_tag_error_and_ok_transitions(env: Env) -> None:
    def hook(c: int, d: FakeDriver) -> None:
        d.values["Shared"] = 5
        if 2 <= c < 4:
            d.errors["Shared"] = "boom"
        else:
            d.errors.pop("Shared", None)

    env.script.hook = hook
    _, lg, lines = run_logger(env, ["Shared", "Motor1_Run"])
    events = [
        (e["type"], e["tag"]) for e in lines if e.get("type", "").startswith("tag_")
    ]
    assert events == [("tag_error", "Shared"), ("tag_ok", "Shared")]
    err = next(e for e in lines if e.get("type") == "tag_error")
    assert err["error"] == "boom" and err["s"] == 0.2
    # value is re-logged after recovery
    assert [r["s"] for r in rows_of(lines) if "Shared" in r["v"]] == [0.0, 0.4]
    summary = get_logger_summary(env.registry, "log1")
    assert summary["tags"]["Shared"]["errors"] == 1


def test_comm_loss_and_recovery(env: Env) -> None:
    def hook(c: int, d: FakeDriver) -> None:
        if 3 <= c < 6:
            raise CommError("link down")

    env.script.hook = hook
    _, lg, lines = run_logger(env, ["Shared"], max_samples=8)
    kinds = [e["type"] for e in lines if e.get("type", "").startswith("comm_")]
    assert kinds == ["comm_error", "comm_restored"]
    down = next(e for e in lines if e.get("type") == "comm_error")
    up = next(e for e in lines if e.get("type") == "comm_restored")
    assert up["s"] - down["s"] >= 2.0
    assert "link down" in down["error"]
    assert lines[-1]["reason"] == "max_samples" and lg.status == "stopped"
    outages = get_logger_summary(env.registry, "log1")["comm_outages"]
    assert outages == [{"start_s": down["s"], "end_s": up["s"]}]


def test_max_duration_and_overruns(env: Env) -> None:
    env.script.hook = lambda c, d: setattr(env.clock, "t", env.clock.t + 0.35)
    _, lg, lines = run_logger(env, ["Shared"], max_samples=None, max_duration_s=2)
    assert lines[-1]["reason"] == "max_duration"
    assert lg.overruns > 0
    ss = [ln["s"] for ln in lines if "v" in ln]
    assert all(b > a for a, b in zip(ss, ss[1:], strict=False))


def test_data_filter_and_pagination(env: Env) -> None:
    env.script.hook = stepped
    _, _, _ = run_logger(env, ["Shared", "Motor1_Run"], mode="every_sample")
    out = get_logger_data(env.registry, "log1", limit=4, offset=0)
    assert out["total"] == 6 and out["next_offset"] == 4 and len(out["rows"]) == 4
    assert out["header"]["type"] == "header"
    tail = get_logger_data(env.registry, "log1", limit=4, offset=4)
    assert len(tail["rows"]) == 2 and "next_offset" not in tail
    window = get_logger_data(env.registry, "log1", since_s=0.2, until_s=0.3)
    assert [r["s"] for r in window["rows"]] == [0.2, 0.3]
    only = get_logger_data(env.registry, "log1", tags=["Motor1_Run"], limit=1)
    assert list(only["rows"][0]["v"]) == ["Motor1_Run"]
    with pytest.raises(LogixTagError, match="not in this logger"):
        get_logger_data(env.registry, "log1", tags=["Nope"])
    with pytest.raises(LogixTagError, match="Unknown logger"):
        get_logger_data(env.registry, "log99")


def test_summary(env: Env) -> None:
    env.script.hook = stepped
    run_logger(env, ["Shared", "Motor1_Run", "Parts"])
    s = get_logger_summary(env.registry, "log1")
    assert s["samples"] == 6 and s["duration_s"] == 0.5 and s["status"] == "stopped"
    assert s["interval_ms_actual"] == pytest.approx(100)
    flag = s["tags"]["Motor1_Run"]
    assert flag["type"] == "bool" and (flag["first"], flag["last"]) == (False, True)
    assert (flag["rising"], flag["falling"]) == (1, 0)
    assert flag["time_false_s"] == pytest.approx(0.3)
    assert flag["time_true_s"] == pytest.approx(0.2)
    assert flag["last_change_s"] == 0.3
    num = s["tags"]["Shared"]
    assert (num["min"], num["max"], num["first"], num["last"]) == (0, 2, 0, 2)
    assert num["changes"] == 2 and num["mean"] == pytest.approx(0.8)
    other = s["tags"]["Parts"]
    assert other["type"] == "other" and other["changes"] == 5
    assert other["distinct"][0] == [0] * 10 and len(other["distinct"]) == 6
    only = get_logger_summary(env.registry, "log1", tags=["Shared"])
    assert list(only["tags"]) == ["Shared"]


def test_csv_forward_fill(env: Env) -> None:
    env.script.hook = stepped
    run_logger(env, ["Shared", "Motor1_Run", "Parts"])
    out = export_logger_csv(env.registry, "log1")
    assert out["columns"] == ["time", "s", "Shared", "Motor1_Run", "Parts"]
    assert out["file"].endswith(".csv")
    with open(out["file"], newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == out["columns"]
    first = dict(zip(rows[0], rows[1], strict=True))
    assert first["Motor1_Run"] == "0" and first["Shared"] == "0"
    assert first["Parts"] == json.dumps([0] * 10, separators=(",", ":"))
    flagged = [dict(zip(rows[0], r, strict=True)) for r in rows[1:]]
    assert flagged[-1]["Motor1_Run"] == "1"  # forward-filled bool
    assert len(rows) - 1 == out["rows"]


def test_five_logger_cap(env: Env) -> None:
    ids = [start_logger(env.registry, "10.0.0.1", ["Shared"])["id"] for _ in range(5)]
    with pytest.raises(LogixTagError, match="5 loggers"):
        start_logger(env.registry, "10.0.0.1", ["Shared"])
    stopped = stop_logger(env.registry, ids[0])
    assert stopped["status"] == "stopped" and stopped["stop_reason"] == "requested"
    assert stop_logger(env.registry, ids[0])["status"] == "stopped"
    assert start_logger(env.registry, "10.0.0.1", ["Shared"])["id"] == "log6"
    assert len(list_loggers(env.registry)) == 6


def test_shutdown_writes_footer(env: Env) -> None:
    out = start_logger(env.registry, "10.0.0.1", ["Shared"])
    env.registry.stop_all("shutdown")
    lines = read_log(env.registry.get(out["id"]).path)
    assert lines[-1]["type"] == "stopped" and lines[-1]["reason"] == "shutdown"


def test_interval_clamped_and_caps(env: Env) -> None:
    out = start_logger(
        env.registry, "10.0.0.1", ["Shared"], interval_ms=1, max_duration_s=10**9
    )
    assert out["interval_ms"] == 50 and out["max_duration_s"] == 86400
    with pytest.raises(LogixTagError, match="Too many"):
        start_logger(env.registry, "10.0.0.1", [f"T{i}" for i in range(101)])
    with pytest.raises(LogixTagError, match="mode"):
        start_logger(env.registry, "10.0.0.1", ["Shared"], mode="bogus")


def test_start_logger_blank_host(env: Env) -> None:
    with pytest.raises(LogixTagError, match="No controller host"):
        start_logger(env.registry, " ", ["Shared"])


def test_threaded_logger_runs_to_completion(env: Env) -> None:
    reg = LoggerRegistry(
        env.config,
        manager_factory=env.make_manager,
        clock=env.clock.clock(),
        threaded=True,
    )
    env.script.hook = stepped
    out = reg.start(["Shared"], None, "10.0.0.1", 100, "on_change", 0, None, 60, 5)
    lg = reg.get(out["id"])
    lg._thread.join(5)
    assert lg.status == "stopped" and lg.samples == 5
    reg.stop_all()


def test_sample_tags_with_injected_clock(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logger_mod, "CLOCK", env.clock.clock())
    env.script.hook = stepped
    manager = env.make_manager()
    out = sample_tags(
        manager,
        "10.0.0.1",
        ["Shared", "Motor1_Run", "Nope"],
        duration_s=0.5,
        interval_ms=100,
    )
    assert out["samples"] == 6
    assert out["initial"] == {"Shared": 0, "Motor1_Run": False}
    assert out["changes"] == [
        {"t": 0.2, "tag": "Shared", "value": 1},
        {"t": 0.3, "tag": "Motor1_Run", "value": True},
        {"t": 0.4, "tag": "Shared", "value": 2},
    ]
    assert out["final"] == {"Shared": 2, "Motor1_Run": True}
    assert out["change_counts"] == {"Shared": 2, "Motor1_Run": 1}
    assert out["interval_ms_actual"] == pytest.approx(100)
    assert out["rejected"][0]["tag"] == "Nope"
    assert out["start"].startswith("2026-01-01T12:00:00")


def test_sample_tags_caps(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logger_mod, "CLOCK", env.clock.clock())
    manager = env.make_manager()
    out = sample_tags(manager, "10.0.0.1", ["Shared"], duration_s=999, interval_ms=1)
    assert out["duration_s"] == 30
    assert out["samples"] == 601  # 50 ms floor over 30 s, inclusive
    with pytest.raises(LogixTagError, match="Too many"):
        sample_tags(manager, "10.0.0.1", [f"T{i}" for i in range(101)])


def test_connection_released_when_logger_finishes(env: Env) -> None:
    _, lg, _ = run_logger(env, ["Shared"])
    assert lg.manager._entries["10.0.0.1"].driver is None


def test_connection_released_when_validation_fails(env: Env) -> None:
    managers: list[ConnectionManager] = []

    def factory() -> ConnectionManager:
        m = env.make_manager()
        managers.append(m)
        return m

    reg = LoggerRegistry(
        env.config, manager_factory=factory, clock=env.clock.clock(), threaded=False
    )
    with pytest.raises(LogixTagError):
        reg.start(["NoSuchTag"], None, "10.0.0.1", 100, "on_change", 0, None, 60, 5)
    assert managers[0]._entries["10.0.0.1"].driver is None


def test_same_name_same_second_does_not_overwrite(env: Env) -> None:
    a = start_logger(env.registry, "10.0.0.1", ["Shared"], name="run", max_samples=1)
    b = start_logger(env.registry, "10.0.0.1", ["Shared"], name="run", max_samples=1)
    assert a["file"] != b["file"]
