from __future__ import annotations

import datetime

import pytest
from pycomm3 import CommError, Tag

from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager


def make_tag(
    name,
    data_type="DINT",
    dims=None,
    tag_type="atomic",
    access="Read/Write",
    alias=False,
):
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


def default_tags():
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


class FakeDriver:
    def __init__(self, host="fake", tags=None):
        self.host = host
        self.tags = tags if tags is not None else default_tags()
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
        }
        self.opened = False
        self.closed = 0
        self.read_calls: list[tuple] = []
        self.fail_next: list[Exception] = []
        self.refreshed = 0

    def open(self):
        self.opened = True
        return True

    def close(self):
        self.closed += 1
        self.opened = False

    def get_tag_list(self, program=None, cache=True, tag_namespace_filter=""):
        self.refreshed += 1
        return list(self.tags.values())

    def get_plc_time(self):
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

    def read(self, *names):
        self.read_calls.append(names)
        if self.fail_next:
            raise self.fail_next.pop(0)
        out = []
        for n in names:
            if n in self.values:
                out.append(Tag(n, self.values[n], "DINT", None))
            elif n.split(".")[0] in self.tags and n.split(".")[0] in ("Hidden_Tag",):
                out.append(Tag(n, None, None, "Tag not externally accessible"))
            else:
                out.append(Tag(n, None, None, f"Tag doesn't exist - {n}"))
        return out[0] if len(out) == 1 else out


@pytest.fixture
def drivers():
    return []


@pytest.fixture
def make_manager(drivers):
    def _make(**cfg):
        def factory(host, timeout):
            d = FakeDriver(host)
            drivers.append(d)
            return d

        return ConnectionManager(Config(**cfg), driver_factory=factory)

    return _make


@pytest.fixture
def manager(make_manager):
    return make_manager(host="10.0.0.1")


__all__ = ["CommError"]
