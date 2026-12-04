from __future__ import annotations

import json
from typing import TYPE_CHECKING

from logix_tag_mcp import create_server
from logix_tag_mcp.config import Config
from logix_tag_mcp.tools import controller_info, list_tags, read_tags

if TYPE_CHECKING:
    from logix_tag_mcp.connection import ConnectionManager


def names(result: dict[str, list[dict[str, object]]]) -> list[object]:
    return [t["tag"] for t in result["tags"]]


def test_controller_info(manager: ConnectionManager) -> None:
    info = controller_info(manager, "10.0.0.1")
    assert info["name"] == "TestPLC"
    assert info["revision"] == "36.11"
    assert info["programs"] == ["MainProgram", "Other"]
    assert info["time"] == {
        "controller_clock": "1970-01-01T00:00:00.000123",
        "microseconds": 123,
    }
    assert "local time" in info["time_note"]
    json.dumps(info)


def test_list_hidden_excluded(manager: ConnectionManager) -> None:
    out = list_tags(manager, "10.0.0.1")
    assert not any(n.startswith(("__", "Cxn:")) for n in names(out))
    assert out["total"] == 17


def test_list_entry_shape(manager: ConnectionManager) -> None:
    out = list_tags(manager, "10.0.0.1", filter="Parts")
    assert out["tags"] == [
        {
            "tag": "Parts",
            "name": "Parts",
            "data_type": "DINT",
            "dimensions": [10],
            "tag_type": "atomic",
            "external_access": "Read/Write",
            "program": None,
        }
    ]
    prog = list_tags(manager, "10.0.0.1", filter="alias1")["tags"][0]
    assert (
        prog["program"] == "MainProgram"
        and prog["name"] == "Alias1"
        and prog["alias"] is True
    )


def test_list_filters(manager: ConnectionManager) -> None:
    assert names(list_tags(manager, "10.0.0.1", filter="motor1_r")) == ["Motor1_Run"]
    assert names(list_tags(manager, "10.0.0.1", filter="Program:*.Shared")) == [
        "Program:MainProgram.Shared"
    ]
    assert names(list_tags(manager, "10.0.0.1", filter="Shared*")) == [
        "Program:MainProgram.Shared",
        "Shared",
    ]
    assert names(list_tags(manager, "10.0.0.1", program="other")) == [
        "Program:Other.Step"
    ]
    assert all(
        ":" not in n
        for n in names(
            list_tags(
                manager, "10.0.0.1", program="controller", include_module_io=False
            )
        )
    )
    assert "Local:1:I" not in names(
        list_tags(manager, "10.0.0.1", include_module_io=False)
    )
    assert names(list_tags(manager, "10.0.0.1", data_type="timer")) == [
        "Program:MainProgram.Timer1"
    ]


def test_list_pagination(manager: ConnectionManager) -> None:
    p1 = list_tags(manager, "10.0.0.1", limit=4)
    assert len(p1["tags"]) == 4 and p1["next_offset"] == 4 and p1["total"] == 17
    p3 = list_tags(manager, "10.0.0.1", offset=14, limit=4)
    assert len(p3["tags"]) == 3 and "next_offset" not in p3
    assert list_tags(manager, "10.0.0.1", limit=999999)["limit"] == 1000


def test_read_resolves_and_reports(manager: ConnectionManager) -> None:
    out = read_tags(
        manager,
        "10.0.0.1",
        ["Timer1", "Timer1.DN", "Shared"],
        program="mainprogram",
    )
    assert out[0] == {
        "tag": "Timer1",
        "resolved": "Program:MainProgram.Timer1",
        "value": {"PRE": 100, "ACC": 5, "EN": False},
        "data_type": "DINT",
    }
    assert out[1]["resolved"] == "Program:MainProgram.Timer1.DN"
    assert out[2]["value"] == 2
    assert "error" not in out[0]


def test_read_partial_failure_with_suggestions(manager: ConnectionManager) -> None:
    out = read_tags(manager, "10.0.0.1", ["Motor1_Run", "Motor1_Rn"])
    assert out[0]["value"] is True
    assert "doesn't exist" in out[1]["error"]
    assert "value" not in out[1]
    assert "Motor1_Run" in out[1]["suggestions"]


def test_read_external_access_hint(manager: ConnectionManager) -> None:
    out = read_tags(manager, "10.0.0.1", ["Hidden_Tag"])
    assert "error" in out[0]
    assert "External Access" in out[0]["hint"]


def test_read_too_many(manager: ConnectionManager) -> None:
    import pytest

    from logix_tag_mcp.connection import LogixTagError

    with pytest.raises(LogixTagError, match="Too many"):
        read_tags(manager, "10.0.0.1", ["a"] * 501)
    with pytest.raises(LogixTagError):
        read_tags(manager, "10.0.0.1", [])


CONTROLLER_TOOLS = {
    "controller_info",
    "list_tags",
    "read_tags",
    "read_struct",
    "get_data_type",
    "refresh_tag_list",
    "sample_tags",
    "start_logger",
}


def test_server_registers_tools() -> None:
    import anyio

    server = create_server(Config())
    tools = anyio.run(server.list_tools)
    assert sorted(t.name for t in tools) == [
        "controller_info",
        "export_logger_csv",
        "get_data_type",
        "get_logger_data",
        "get_logger_summary",
        "list_loggers",
        "list_tags",
        "read_struct",
        "read_tags",
        "refresh_tag_list",
        "sample_tags",
        "start_logger",
        "stop_logger",
    ]
    for t in tools:
        if t.name in CONTROLLER_TOOLS:
            assert "host" in t.input_schema["required"], t.name
    schema = next(t for t in tools if t.name == "read_tags").input_schema
    assert "manager" not in schema["properties"]
    schema = next(t for t in tools if t.name == "start_logger").input_schema
    assert "registry" not in schema["properties"]
    by_name = {t.name: t for t in tools}
    assert by_name["start_logger"].annotations.read_only_hint is False
    assert by_name["start_logger"].annotations.destructive_hint is False
    assert by_name["get_logger_summary"].annotations.read_only_hint is True
