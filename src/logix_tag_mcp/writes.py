"""write_tag: validated, audited writes to a running controller."""

from __future__ import annotations

import fnmatch
import json
import math
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pycomm3 import CommError, PycommError

from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.names import resolve, split_base
from logix_tag_mcp.structs import read_many, type_at
from logix_tag_mcp.values import to_jsonable

if TYPE_CHECKING:
    from pycomm3 import LogixDriver

AUDIT_FILE = "writes.jsonl"
FLOAT_REL_TOL = 1e-6
REAL_MAX = 3.4028235e38

INT_RANGES: dict[str, tuple[int, int]] = {
    "SINT": (-(2**7), 2**7 - 1),
    "INT": (-(2**15), 2**15 - 1),
    "DINT": (-(2**31), 2**31 - 1),
    "LINT": (-(2**63), 2**63 - 1),
    "USINT": (0, 2**8 - 1),
    "UINT": (0, 2**16 - 1),
    "UDINT": (0, 2**32 - 1),
    "ULINT": (0, 2**64 - 1),
}

_REFUSE_COMPOSITE = (
    "Cannot write a whole {what}; write individual atomic members or elements "
    "(e.g. `Tag.Member` or `Tag[3]`)."
)
_audit_lock = threading.Lock()


def _bad(value: Any, data_type: str, why: str) -> LogixTagError:
    return LogixTagError(f"Cannot write {value!r} to a {data_type}: {why}.")


def coerce(
    value: Any, data_type: str, string_max: int | None = None
) -> bool | int | float | str:
    """Convert a JSON value for the target Logix type.

    Args:
        value: The value as given by the agent.
        data_type: Logix data type name (BOOL, SINT, ..., REAL, LREAL or a string
            type name).
        string_max: Maximum string length if the target is a string type (the size
            of the DATA array), else None.

    Returns:
        A Python bool, int, float or str ready for pycomm3.

    Raises:
        LogixTagError: If the value is invalid or the type is not writable.
    """
    if string_max is not None:
        return _coerce_string(value, data_type, string_max)
    dtype = data_type.upper()
    if dtype == "BOOL":
        return _coerce_bool(value)
    if dtype in INT_RANGES:
        return _coerce_int(value, dtype)
    if dtype in ("REAL", "LREAL"):
        return _coerce_real(value, dtype)
    raise LogixTagError(
        f"Writing type {data_type!r} is not supported; write individual atomic "
        "members (BOOL, integer, REAL, STRING) instead."
    )


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
    raise _bad(value, "BOOL", "use true/false or 0/1")


def _coerce_int(value: Any, dtype: str) -> int:
    if isinstance(value, bool):
        raise _bad(value, dtype, "booleans are not integers")
    number: int | None = None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float | str):
        try:
            number = int(value.strip(), 10) if isinstance(value, str) else None
        except ValueError:
            number = None
        if number is None:
            try:
                as_float = float(value)
            except ValueError:
                raise _bad(value, dtype, "not a number") from None
            if not math.isfinite(as_float) or not as_float.is_integer():
                raise _bad(value, dtype, "not a finite whole number")
            number = int(as_float)
    if number is None:
        raise _bad(value, dtype, "not a number")
    low, high = INT_RANGES[dtype]
    if not low <= number <= high:
        raise _bad(value, dtype, f"out of range {low}..{high}")
    return number


def _coerce_real(value: Any, dtype: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise _bad(value, dtype, "not a number")
    try:
        number = float(value.strip() if isinstance(value, str) else value)
    except (ValueError, OverflowError):
        raise _bad(value, dtype, "not a number") from None
    if not math.isfinite(number):
        raise _bad(value, dtype, "value must be finite")
    if dtype == "REAL" and abs(number) > REAL_MAX:
        raise _bad(value, dtype, f"exceeds REAL range (+/-{REAL_MAX:g})")
    return number


def _coerce_string(value: Any, data_type: str, string_max: int) -> str:
    if not isinstance(value, str):
        raise _bad(value, data_type, "value must be a string")
    try:
        encoded = value.encode("iso-8859-1")
    except UnicodeEncodeError:
        raise _bad(
            value, data_type, "only ISO-8859-1 characters are supported"
        ) from None
    if len(encoded) > string_max:
        raise _bad(
            value,
            data_type,
            f"{len(encoded)} characters exceeds the maximum {string_max}",
        )
    return value


def values_equal(a: Any, b: Any) -> bool:
    """Equality with a relative tolerance for floats."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, float | int) and isinstance(b, float | int):
        return math.isclose(a, b, rel_tol=FLOAT_REL_TOL, abs_tol=1e-12)
    return a == b


def _string_max(tdict: dict[str, Any]) -> int | None:
    internal = tdict.get("internal_tags") or {}
    if "LEN" in internal and "DATA" in internal:
        return tdict.get("string") or internal["DATA"].get("array") or None
    return None


def append_audit(log_dir: str, record: dict[str, Any]) -> str | None:
    """Append one audit line; returns an error string instead of raising."""
    try:
        path = Path(log_dir) / AUDIT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            record, separators=(",", ":"), ensure_ascii=False, default=str
        )
        with _audit_lock, path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _allowed(resolved: str, patterns: tuple[str, ...]) -> bool:
    name = resolved.lower()
    return any(fnmatch.fnmatchcase(name, p.lower()) for p in patterns)


def _prepare(
    driver: LogixDriver,
    manager: ConnectionManager,
    tag: str,
    value: Any,
    program: str | None,
    expected_current: Any,
    has_expected: bool,
) -> dict[str, Any]:
    """Validation and pre-read. Returns a dict with `outcome` set on refusal."""
    known = driver.tags
    resolved = resolve(tag, program, known)
    out: dict[str, Any] = {"resolved": resolved}
    patterns = manager.config.write_allowlist
    if patterns and not _allowed(resolved, patterns):
        out.update(
            outcome="refused_validation",
            error=f"{resolved!r} is not in the write allowlist: {list(patterns)}.",
        )
        return out
    info = type_at(resolved, known)
    if info is None or "{" in resolved:
        out.update(
            outcome="refused_validation",
            error=(
                f"Cannot write {resolved!r}: unknown tag or unsupported path. Write "
                "a single atomic tag, member or element (no `{n}` ranges)."
            ),
        )
        return out
    out["data_type"] = info["data_type"]
    base, _ = split_base(resolved)
    base_tag = known.get(base)
    if base_tag and str(base_tag.get("external_access")).strip().lower() == "read only":
        out.update(
            outcome="refused_validation",
            error=f"{base!r} has External Access 'Read Only' and cannot be written.",
        )
        return out
    string_max = None
    try:
        if info["count"]:
            raise LogixTagError(_REFUSE_COMPOSITE.format(what="array"))
        if info["type"] is not None:
            string_max = _string_max(info["type"])
            if string_max is None:
                raise LogixTagError(_REFUSE_COMPOSITE.format(what="struct"))
        coerced = coerce(value, info["data_type"], string_max)
        expected = (
            coerce(expected_current, info["data_type"], string_max)
            if has_expected
            else None
        )
    except LogixTagError as exc:
        out.update(outcome="refused_validation", error=str(exc))
        return out
    res = read_many(driver, [resolved])[0]
    if res.error:
        out.update(outcome="write_failed", error=f"Pre-read failed: {res.error}")
        return out
    old = to_jsonable(res.value)
    out.update(old=old, coerced=coerced)
    if has_expected and not values_equal(old, expected):
        out.update(
            outcome="refused_expected_mismatch",
            error=(
                f"Current value {old!r} does not match expected_current "
                f"{expected_current!r}; nothing was written."
            ),
        )
    return out


def write_tag(
    manager: ConnectionManager,
    host: str,
    tag: str,
    value: Any,
    program: str | None = None,
    expected_current: Any = None,
) -> dict[str, Any]:
    """WARNING: changes a value in a running controller; can make machinery move.

    This writes to live equipment and can start motion or change machine state.
    Only use it when the user has explicitly asked for this specific write. Read
    the tag first and pass `expected_current` (compare-and-set: the write is
    refused if the current value differs). The check is not atomic in the PLC
    sense: controller logic can change the value between the check and the write.
    Only single atomic values are writable (BOOL, integers, REAL, STRING); whole
    structs and arrays are refused, so write members or elements. The value is
    validated and range-checked against the tag's type, then written and read
    back. Writes are never retried automatically. Tags can be restricted by a
    server-side allowlist and Read Only tags are refused. Every attempt, including
    refusals, is appended to `writes.jsonl` in the log directory.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        tag: Tag name, bare (with `program`) or full, e.g. `Program:Main.Setpoint`.
        value: New value: true/false or 0/1 for BOOL, a whole number for integer
            types, a number for REAL, a string for STRING.
        program: Program scope used to resolve a bare name (case-insensitive).
        expected_current: If given, only write when the tag currently holds this
            value (floats compared with a 1e-6 relative tolerance).

    Returns:
        {tag, resolved (if different), data_type, old, requested, readback, outcome,
        error, note, audit_error}. `outcome` is written, written_readback_differs,
        refused_validation, refused_expected_mismatch, write_failed or comm_error.

    Raises:
        LogixTagError: If the host is blank or not allowed, or the controller is
            unreachable before anything was attempted (an audit line is still written).
    """
    record: dict[str, Any] = {
        "t": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "host": host,
        "tag": tag,
        "resolved": None,
        "data_type": None,
        "requested": to_jsonable(value),
        "old": None,
        "readback": None,
        "outcome": None,
        "error": None,
    }
    log_dir = manager.config.log_dir

    def _audit() -> str | None:
        return append_audit(log_dir, record)

    try:
        record["host"] = manager.resolve_host(host)
        prep = manager.run(
            host,
            lambda d: _prepare(
                d,
                manager,
                tag,
                value,
                program,
                expected_current,
                expected_current is not None,
            ),
        )
    except LogixTagError as exc:
        record.update(outcome="comm_error", error=str(exc))
        _audit()
        raise

    resolved = prep["resolved"]
    record.update(
        resolved=resolved,
        data_type=prep.get("data_type"),
        old=prep.get("old"),
    )
    result: dict[str, Any] = {"tag": tag}
    if resolved != tag:
        result["resolved"] = resolved
    if prep.get("data_type"):
        result["data_type"] = prep["data_type"]

    def _finish(**fields: Any) -> dict[str, Any]:
        result.update({k: v for k, v in fields.items() if v is not None})
        record.update(
            outcome=result["outcome"],
            error=result.get("error"),
            readback=result.get("readback"),
        )
        audit_error = _audit()
        if audit_error:
            result["audit_error"] = audit_error
        return result

    if "old" in prep:
        result["old"] = prep["old"]
    if prep.get("outcome"):
        fields = {"outcome": prep["outcome"], "error": prep.get("error")}
        if "coerced" in prep:
            fields["requested"] = to_jsonable(prep["coerced"])
        return _finish(**fields)

    coerced = prep["coerced"]
    result["requested"] = to_jsonable(coerced)

    def _write(driver: LogixDriver) -> tuple[str | None, Any]:
        try:
            res = driver.write((resolved, coerced))
        except PycommError as exc:
            if isinstance(exc, CommError):
                raise
            # pycomm3 refused the request itself (nothing sent).
            return f"{type(exc).__name__}: {exc}", None
        if isinstance(res, list):
            res = res[0]
        if res.error:
            return str(res.error), None
        return None, read_many(driver, [resolved])[0]

    try:
        write_error, back = manager.run(host, _write, retry=False)
    except LogixTagError as exc:
        return _finish(
            outcome="comm_error",
            error=str(exc),
            note=(
                "The write may or may not have been applied and was not retried. "
                "Re-read the tag before trying again."
            ),
        )
    if write_error:
        return _finish(outcome="write_failed", error=write_error)
    if back.error:
        return _finish(
            outcome="written_readback_differs",
            error=f"Readback failed: {back.error}",
            note="The write was accepted but the readback failed; re-read the tag.",
        )
    readback = to_jsonable(back.value)
    if values_equal(readback, coerced):
        return _finish(outcome="written", readback=readback)
    return _finish(
        outcome="written_readback_differs",
        readback=readback,
        note=(
            "Readback differs from the requested value: controller logic may be "
            "overwriting this tag every scan, or it may be an output driven by logic."
        ),
    )
