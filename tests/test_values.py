import datetime
import json

from logix_tag_mcp.values import to_jsonable


def test_to_jsonable() -> None:
    value = {
        "b": b"\x01\xff",
        "dt": datetime.datetime(2026, 1, 2, 3, 4, 5),
        "nan": float("nan"),
        "inf": float("inf"),
        "ninf": float("-inf"),
        "list": [1, 2.5, (True, None)],
        "nested": {"x": {"y": b""}},
    }
    out = to_jsonable(value)
    assert out["b"] == "01ff"
    assert out["dt"] == "2026-01-02T03:04:05"
    assert out["nan"] == "NaN"
    assert out["inf"] == "Infinity"
    assert out["ninf"] == "-Infinity"
    assert out["list"] == [1, 2.5, [True, None]]
    assert out["nested"] == {"x": {"y": ""}}
    json.dumps(out, allow_nan=False)
