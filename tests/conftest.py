from __future__ import annotations

import datetime
import os
from typing import TYPE_CHECKING, Any

import pytest
from pycomm3 import CommError, Tag

from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager

if TYPE_CHECKING:
    from collections.abc import Callable

TEST_HOST_ENV_VAR = "LOGIX_TAG_MCP_TEST_HOST"


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Skip `integration` tests unless a test controller is configured."""
    if os.environ.get(TEST_HOST_ENV_VAR):
        return
    skip = pytest.mark.skip(reason=f"{TEST_HOST_ENV_VAR} not set (needs a real PLC)")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def plc_host() -> str:
    """Address of the real controller used by `integration` tests."""
    host = os.environ.get(TEST_HOST_ENV_VAR)
    if not host:
        pytest.skip(f"{TEST_HOST_ENV_VAR} not set (needs a real PLC)")
    return host


def make_tag(
    name: str,
    data_type: str = "DINT",
    dims: list[int] | None = None,
    tag_type: str = "atomic",
    access: str = "Read/Write",
    alias: bool = False,
) -> dict[str, Any]:
    dims = dims or [0, 0, 0]
    return {
        "tag_name": name,
        "data_type_name": data_type,
        "dim": sum(1 for d in dims if d),
        "dimensions": dims,
        "tag_type": tag_type,
        "external_access": access,
        "alias": alias,
    }


def default_tags() -> dict[str, dict[str, Any]]:
    tags = [
        make_tag("Motor1_Run", "BOOL"),
        make_tag("Conveyor_Speed", "REAL"),
        make_tag("Shared", "DINT"),
        make_tag("Parts", "DINT", dims=[10, 0, 0]),
        make_tag("Hidden_Tag", "DINT", access="None"),
        make_tag("__Hidden", "DINT"),
        make_tag("Cxn:Something", "DINT"),
        make_tag("Local:1:I", "AB:Local_DI:I:0", tag_type="struct"),
        make_tag("Program:MainProgram.Timer1", "TIMER", tag_type="struct"),
        make_tag("Program:MainProgram.Shared", "DINT"),
        make_tag("Program:MainProgram.Alias1", "BOOL", alias=True),
        make_tag("Program:Other.Step", "DINT"),
    ]
    return {t["tag_name"]: t for t in tags}


def _member(
    name: str,
    dtype: str = "DINT",
    array: int = 0,
    bit: int | None = None,
    tdict: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    info: dict[str, Any] = {
        "tag_type": "struct" if tdict else "atomic",
        "data_type_name": dtype,
        "array": array,
    }
    if bit is not None:
        info["bit"] = bit
    if tdict:
        info["data_type"] = tdict
    return name, info


def _tdict(name: str, *members: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "attributes": [m[0] for m in members if not m[0].startswith("__")],
        "internal_tags": dict(members),
    }


def default_data_types() -> dict[str, dict[str, Any]]:
    limits = _tdict("Limits", _member("Lo", "REAL"), _member("Hi", "REAL"))
    recipe = _tdict(
        "Recipe",
        _member("Count"),
        _member("Limits", "Limits", tdict=limits),
        _member("Steps", "DINT", array=3),
        _member("Flags", "DWORD", array=1),
    )
    point = _tdict(
        "PointIn", _member("Data", "BOOL", bit=0), _member("Fault", "BOOL", bit=1)
    )
    motor = _tdict(
        "MotorAOI",
        _member("Cmd"),
        _member("Status"),
        _member("__BitHost00", "SINT"),
        _member("Local1"),
    )
    module = _tdict(
        "ModuleIn",
        _member("Fault"),
        _member("Pt00", "PointIn", tdict=point),
        _member("Pad", "SINT"),
    )
    return {t["name"]: t for t in (limits, recipe, point, motor, module)}


def struct_tags(types: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        make_tag("Recipe1", "Recipe", tag_type="struct")
        | {"data_type": types["Recipe"]},
        make_tag("Recipes", "Recipe", dims=[4, 0, 0], tag_type="struct")
        | {"data_type": types["Recipe"]},
        make_tag("Motor1", "MotorAOI", tag_type="struct")
        | {"data_type": types["MotorAOI"]},
        make_tag("Local:2:I", "ModuleIn", tag_type="struct")
        | {"data_type": types["ModuleIn"]},
        make_tag("Bits", "DWORD", dims=[2, 0, 0]),
        make_tag("Matrix", "DINT", dims=[3, 4, 0]),
        make_tag("BigArr", "DINT", dims=[1500, 0, 0]),
    ]


class FakeDriver:
    def __init__(
        self, host: str = "fake", tags: dict[str, dict[str, Any]] | None = None
    ) -> None:
        self.host = host
        self.data_types = default_data_types()
        if tags is None:
            tags = default_tags()
            tags.update({t["tag_name"]: t for t in struct_tags(self.data_types)})
        self.tags = tags
        self.denied = {"Motor1", "Local:2:I", "Local:2:I.Pt00"}
        self.errors = {
            "Motor1.Local1": "Path destination unknown",
            "Local:2:I.Pad": "Path destination unknown",
        }
        self.info = {
            "name": "TestPLC",
            "product_name": "1756-L83E ",
            "vendor": "Vendor",
            "product_type": "Programmable Logic Controller",
            "revision": {"major": 36, "minor": 11},
            "serial": "deadbeef",
            "keyswitch": "REMOTE RUN",
            "programs": {"MainProgram": {}, "Other": {}},
            "tasks": {"MainTask": {}},
            "modules": {"Local": {}},
        }
        self.values = {
            "Motor1_Run": True,
            "Conveyor_Speed": 1.5,
            "Shared": 1,
            "Program:MainProgram.Shared": 2,
            "Program:MainProgram.Timer1": {"PRE": 100, "ACC": 5, "EN": False},
            "Program:MainProgram.Timer1.DN": False,
            "Program:MainProgram.Alias1": True,
            "Program:Other.Step": 7,
            "Recipe1": {"Count": 1, "Limits": {"Lo": 0.0, "Hi": 9.5}},
            "Recipe1.Count": 1,
            "Motor1.Cmd": 11,
            "Motor1.Status": 22,
            "Local:2:I.Fault": 0,
            "Local:2:I.Pt00.Data": True,
            "Local:2:I.Pt00.Fault": False,
            "Recipe1.Steps": [4, 5, 6],
            "Recipe1.Flags": [False] * 32,
        }
        self.opened = False
        self.closed = 0
        self.read_calls: list[tuple[str, ...]] = []
        self.fail_next: list[Exception] = []
        self.refreshed = 0
        self.writes: list[tuple[str, object]] = []
        self.write_errors: dict[str, str] = {}
        self.write_raises: list[Exception] = []
        self.overwrite: dict[str, object] = {}

    def open(self) -> bool:
        self.opened = True
        return True

    def close(self) -> None:
        self.closed += 1
        self.opened = False

    def get_tag_list(
        self,
        program: str | None = None,
        cache: bool = True,
        tag_namespace_filter: str = "",
    ) -> list[dict[str, Any]]:
        self.refreshed += 1
        return list(self.tags.values())

    def get_plc_time(self) -> Tag:
        return Tag(
            "get_plc_time",
            {
                "datetime": datetime.datetime(2026, 1, 1),
                "microseconds": 123,
                "string": "Thursday",
            },
            None,
            None,
        )

    def read(self, *names: str) -> Tag | list[Tag]:
        self.read_calls.append(names)
        if self.fail_next:
            raise self.fail_next.pop(0)
        out = [self._read_one(n) for n in names]
        return out[0] if len(out) == 1 else out

    def write(self, *tags_values: object) -> Tag | list[Tag]:
        if len(tags_values) == 2 and isinstance(tags_values[0], str):
            tags_values = (tuple(tags_values),)
        results = []
        for name, value in tags_values:
            self.writes.append((name, value))
            if self.write_raises:
                raise self.write_raises.pop(0)
            if name in self.write_errors:
                results.append(Tag(name, None, None, self.write_errors[name]))
                continue
            self.values[name] = self.overwrite.get(name, value)
            results.append(Tag(name, value, "DINT", None))
        return results[0] if len(results) == 1 else results

    def _read_one(self, name: str) -> Tag:
        if name in self.denied:
            return Tag(name, None, None, "Permission denied")
        if name in self.errors:
            return Tag(name, None, None, self.errors[name])
        base = name
        count = None
        if name.endswith("}"):
            base, _, n = name[:-1].rpartition("{")
            count = int(n)
        root = base.split(".")[0].split("[")[0]
        if root.lower().startswith("program:"):
            root = ".".join(base.split(".")[:2]).split("[")[0]
        if count is not None:
            return Tag(name, self.values.get(base, [0] * count), "DINT[]", None)
        if base in self.values:
            return Tag(name, self.values[base], "DINT", None)
        if root in self.tags and root == "Hidden_Tag":
            return Tag(name, None, None, "Tag not externally accessible")
        if root in self.tags and base != root:
            return Tag(name, 0, "DINT", None)
        return Tag(name, None, None, f"Tag doesn't exist - {name}")


@pytest.fixture
def drivers() -> list[FakeDriver]:
    return []


@pytest.fixture
def make_manager(drivers: list[FakeDriver]) -> Callable[..., ConnectionManager]:
    def _make(**cfg: object) -> ConnectionManager:
        def factory(host: str, timeout: float) -> FakeDriver:
            d = FakeDriver(host)
            drivers.append(d)
            return d

        return ConnectionManager(Config(**cfg), driver_factory=factory)

    return _make


@pytest.fixture
def manager(make_manager: Callable[..., ConnectionManager]) -> ConnectionManager:
    return make_manager()


__all__ = ["CommError"]
