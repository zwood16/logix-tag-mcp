from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from conftest import FakeDriver

from logix_tag_mcp.connection import LogixTagError
from logix_tag_mcp.structs import type_at
from logix_tag_mcp.tools import get_data_type, list_tags, read_struct, read_tags

if TYPE_CHECKING:
    from logix_tag_mcp.connection import ConnectionManager


@pytest.fixture
def tags() -> dict[str, dict[str, object]]:
    return FakeDriver().tags


def test_type_at_members_and_indexes(tags: dict[str, dict[str, object]]) -> None:
    assert type_at("Recipe1", tags)["data_type"] == "Recipe"
    assert type_at("Recipe1", tags)["type"]["name"] == "Recipe"
    assert type_at("Recipe1.Count", tags)["data_type"] == "DINT"
    assert type_at("Recipe1.Limits", tags)["type"]["name"] == "Limits"
    assert type_at("Recipe1.Limits.Hi", tags)["data_type"] == "REAL"
    assert type_at("recipe1.limits.hi", tags)["data_type"] == "REAL"
    assert type_at("Recipes[2].Limits.Lo", tags)["data_type"] == "REAL"
    assert type_at("Recipe1.Nope", tags) is None
    assert type_at("Missing", tags) is None
    assert type_at("Recipe1.__Hidden", tags) is None


def test_type_at_arrays(tags: dict[str, dict[str, object]]) -> None:
    assert type_at("Recipes", tags)["count"] == 4
    assert type_at("Recipes[1]", tags)["count"] is None
    assert type_at("Recipes{2}", tags)["count"] is None
    assert type_at("Recipes[1].Steps", tags)["count"] == 3
    assert type_at("Recipes[1].Steps[2]", tags)["count"] is None
    assert type_at("Matrix", tags)["count"] == 12
    assert type_at("Matrix[1]", tags)["count"] == 4
    assert type_at("Parts", tags)["count"] == 10
    assert type_at("Recipes.Count", tags) is None


def test_type_at_module_and_program_names(tags: dict[str, dict[str, object]]) -> None:
    info = type_at("Local:2:I.Pt00", tags)
    assert info["data_type"] == "PointIn" and info["type"] is not None
    assert type_at("Local:2:I.Pt00.Data", tags)["data_type"] == "BOOL"
    assert type_at("Program:MainProgram.Timer1.DN", tags) is None  # no type dict
    assert type_at("Program:MainProgram.Timer1", tags)["tag_type"] == "struct"
    assert type_at("Parts[1].3", tags)["data_type"] == "BOOL"


def test_dword_presented_as_bool_array(tags: dict[str, dict[str, object]]) -> None:
    info = type_at("Bits", tags)
    assert (info["data_type"], info["count"], info["bool_array"]) == ("BOOL", 64, True)
    assert type_at("Bits[5]", tags)["count"] is None
    assert type_at("Bits[5]", tags)["data_type"] == "BOOL"
    flags = type_at("Recipe1.Flags", tags)
    assert (flags["data_type"], flags["count"]) == ("BOOL", 32)


def test_list_tags_dword_as_bool(manager: ConnectionManager) -> None:
    entry = list_tags(manager, "10.0.0.1", filter="Bits")["tags"][0]
    assert entry["data_type"] == "BOOL" and entry["dimensions"] == [64]
    assert [t["tag"] for t in list_tags(manager, "10.0.0.1", data_type="bool")["tags"]][
        :2
    ] == [
        "Bits",
        "Motor1_Run",
    ]


def test_get_data_type(manager: ConnectionManager) -> None:
    out = get_data_type(manager, "10.0.0.1", "recipe")
    assert out["name"] == "Recipe" and out["member_count"] == 4
    assert out["members"][2] == {
        "name": "Steps",
        "data_type": "DINT",
        "dimensions": [3],
    }
    assert out["members"][3] == {
        "name": "Flags",
        "data_type": "BOOL",
        "dimensions": [32],
    }
    pt = get_data_type(manager, "10.0.0.1", "PointIn")
    assert pt["members"][1] == {"name": "Fault", "data_type": "BOOL", "bit": 1}
    motor = get_data_type(manager, "10.0.0.1", "MotorAOI")
    assert [m["name"] for m in motor["members"]] == ["Cmd", "Status", "Local1"]


def test_get_data_type_not_found(manager: ConnectionManager) -> None:
    with pytest.raises(LogixTagError, match="Recipe"):
        get_data_type(manager, "10.0.0.1", "Recipee")


def test_read_whole_array_suffix(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_tags(
        manager, "10.0.0.1", ["Parts", "Recipe1.Steps", "Recipes[1]", "Parts{2}"]
    )
    names = drivers[0].read_calls[-1]
    assert names == ("Parts{10}", "Recipe1.Steps{3}", "Recipes[1]", "Parts{2}")
    assert out[1]["value"] == [4, 5, 6]
    assert "resolved" not in out[1]


def test_read_bool_array(manager: ConnectionManager, drivers: list[FakeDriver]) -> None:
    out = read_tags(manager, "10.0.0.1", ["Recipe1.Flags", "Bits"])
    assert drivers[0].read_calls[-1] == ("Recipe1.Flags{32}", "Bits{64}")
    assert len(out[0]["value"]) == 32


def test_read_array_cap(manager: ConnectionManager, drivers: list[FakeDriver]) -> None:
    out = read_tags(manager, "10.0.0.1", ["BigArr"])
    assert drivers[0].read_calls[-1] == ("BigArr{1000}",)
    assert out[0]["truncated"] is True and out[0]["total_elements"] == 1500
    assert len(out[0]["value"]) == 1000


def test_read_struct_whole(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_struct(manager, "10.0.0.1", "Recipe1")
    assert out["method"] == "whole" and out["data_type"] == "Recipe"
    assert out["value"]["Count"] == 1
    assert len(drivers[0].read_calls) == 1


def test_read_struct_members(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_struct(manager, "10.0.0.1", "Motor1")
    assert out["method"] == "members"
    assert out["value"] == {"Cmd": 11, "Status": 22}
    assert out["member_errors"] == {"Local1": "Path destination unknown"}
    assert (out["readable"], out["total"]) == (2, 3)
    # whole read, then one batched member read
    assert len(drivers[0].read_calls) == 2
    assert drivers[0].read_calls[1] == ("Motor1.Cmd", "Motor1.Status", "Motor1.Local1")


def test_read_struct_depth(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    one = read_struct(manager, "10.0.0.1", "Local:2:I", depth=1)
    assert one["value"] == {"Fault": 0}
    assert set(one["member_errors"]) == {"Pt00", "Pad"}
    assert (one["readable"], one["total"]) == (1, 3)
    two = read_struct(manager, "10.0.0.1", "Local:2:I", depth=2)
    assert two["value"] == {"Fault": 0, "Pt00": {"Data": True, "Fault": False}}
    assert set(two["member_errors"]) == {"Pad"}
    assert (two["readable"], two["total"]) == (3, 4)


def test_read_struct_depth_clamped_and_non_struct(manager: ConnectionManager) -> None:
    assert (
        read_struct(manager, "10.0.0.1", "Local:2:I", depth=99)["method"] == "members"
    )
    out = read_struct(manager, "10.0.0.1", "Motor1_Run")
    assert out["tag"] == "Motor1_Run" and "method" not in out
    assert read_struct(manager, "10.0.0.1", "Nope")["error"].startswith(
        "Tag doesn't exist"
    )


def test_read_tags_auto_fallback_batched(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_tags(manager, "10.0.0.1", ["Motor1", "Local:2:I", "Motor1_Run"])
    assert out[0]["method"] == "members" and "error" not in out[0]
    assert out[0]["value"] == {"Cmd": 11, "Status": 22}
    assert out[0]["member_errors"] == {"Local1": "Path destination unknown"}
    assert (out[0]["readable"], out[0]["total"]) == (2, 3)
    assert out[1]["method"] == "members" and out[1]["value"] == {"Fault": 0}
    assert out[2]["value"] is True and "method" not in out[2]
    # first batch + exactly one batched fallback read for both structs
    assert len(drivers[0].read_calls) == 2
    assert len(drivers[0].read_calls[1]) == 6


def test_read_tags_other_errors_not_expanded(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_tags(manager, "10.0.0.1", ["Local:2:I.Pt00", "Nope"])
    assert out[0]["method"] == "members"  # struct member, permission denied
    assert "error" in out[1] and "method" not in out[1]


def test_read_struct_members_filter_expanded(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    out = read_struct(
        manager, "10.0.0.1", "Local:2:I", depth=2, members=["*PT00*", "fault"]
    )
    assert out["method"] == "members"
    assert out["value"] == {
        "Fault": 0,
        "Pt00": {"Data": True, "Fault": False},
    }
    assert (out["readable"], out["total"]) == (3, 3)
    # top-level read names are limited; nested level stays unfiltered
    assert drivers[0].read_calls[1] == ("Local:2:I.Fault", "Local:2:I.Pt00")
    assert drivers[0].read_calls[2] == ("Local:2:I.Pt00.Data", "Local:2:I.Pt00.Fault")


def test_read_struct_members_filter_whole(manager: ConnectionManager) -> None:
    out = read_struct(manager, "10.0.0.1", "Recipe1", members=["count"])
    assert out["method"] == "whole" and out["value"] == {"Count": 1}


def test_read_struct_members_no_match(
    manager: ConnectionManager, drivers: list[FakeDriver]
) -> None:
    with pytest.raises(LogixTagError, match="Fault, Pt00, Pad"):
        read_struct(manager, "10.0.0.1", "Local:2:I", members=["zzz*"])
    assert drivers[0].read_calls == []
