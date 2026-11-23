"""Convert pycomm3 values into JSON-safe data."""

from __future__ import annotations

import datetime
import math
from typing import Any


def to_jsonable(value: Any) -> Any:
    """Recursively convert a pycomm3 value into JSON-safe output.

    bytes become hex strings, datetimes ISO strings, and NaN/inf floats strings.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in value]
    return str(value)
