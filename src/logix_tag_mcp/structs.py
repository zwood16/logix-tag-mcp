"""Type lookup, BOOL-array presentation and struct member expansion."""

from __future__ import annotations

import fnmatch
import math
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from pycomm3 import CommError, PycommError, Tag

from logix_tag_mcp.names import split_base

if TYPE_CHECKING:
    from pycomm3 import LogixDriver

MAX_ARRAY_ELEMENTS = 1000
MAX_DEPTH = 3

_TOKEN = re.compile(r"\.([^.\[\]{}]+)|\[([^\]]*)\]|\{(\d+)\}")


def is_hidden_member(name: str) -> bool:
    """Return whether a member name is hidden (starts with two underscores)."""
    return name.startswith("__")


def _lookup(name: str, tags: Mapping[str, Any]) -> Any:
    if name in tags:
        return tags[name]
    lowered = name.lower()
    for key, value in tags.items():
        if key.lower() == lowered:
            return value
    return None


def _dims_info(data_type_name: str, dims: list[int]) -> tuple[str, list[int], bool]:
    """Apply BOOL-array presentation: DWORD[n] is BOOL[32*n]."""
    if data_type_name == "DWORD" and dims:
        return "BOOL", [32 * math.prod(dims)], True
    return data_type_name, dims, False


def present_tag(tag: Mapping[str, Any]) -> tuple[Any, list[int]]:
    """Data type name and non-zero dimensions of a tag-list entry for display."""
    dims = [d for d in (tag.get("dimensions") or []) if d]
    name, dims, _ = _dims_info(str(tag.get("data_type_name")), dims)
    return name, dims


def present_member(info: Mapping[str, Any]) -> tuple[Any, list[int]]:
    """Data type name and dimensions of a type-dict member for display."""
    array = info.get("array") or 0
    name, dims, _ = _dims_info(
        str(info.get("data_type_name")), [array] if array else []
    )
    return name, dims


def type_at(path: str, tags: Mapping[str, Any]) -> dict[str, Any] | None:
    """Walk the type of a resolved full path such as ``Program:X.arr[2].Position``.

    Returns {data_type, tag_type, count, type, bool_array} or None if the path
    cannot be resolved. ``count`` is the element count when the path is an
    unindexed array (None otherwise); ``type`` is the struct type dict or None.
    """
    base, suffix = split_base(path.strip())
    tag = _lookup(base, tags)
    if tag is None:
        return None
    tdict = tag.get("data_type") if isinstance(tag.get("data_type"), dict) else None
    dtype = str(tag.get("data_type_name"))
    tag_type = tag.get("tag_type")
    dims = [d for d in (tag.get("dimensions") or []) if d]
    dtype, dims, bool_array = _dims_info(dtype, dims)
    explicit = False
    pos = 0
    for m in _TOKEN.finditer(suffix):
        if m.start() != pos:
            return None
        pos = m.end()
        member, index, brace = m.groups()
        if brace is not None:
            explicit = True
        elif index is not None:
            k = index.count(",") + 1
            if k > len(dims):
                return None
            dims = dims[k:]
            if bool_array and not dims:
                bool_array = False
        else:
            if dims:
                return None
            if tag_type == "struct" and tdict is not None:
                internal = tdict.get("internal_tags") or {}
                info = _lookup(member, internal)
                if info is None or is_hidden_member(member):
                    return None
                tag_type = info.get("tag_type")
                tdict = (
                    info.get("data_type")
                    if isinstance(info.get("data_type"), dict)
                    else None
                )
                array = info.get("array") or 0
                dtype, dims, bool_array = _dims_info(
                    str(info.get("data_type_name")), [array] if array else []
                )
            elif tag_type == "atomic" and member.isdigit() and not dims:
                dtype, tag_type, tdict = "BOOL", "atomic", None
            else:
                return None
    if pos != len(suffix):
        return None
    return {
        "data_type": dtype,
        "tag_type": tag_type,
        "count": math.prod(dims) if dims and not explicit else None,
        "type": tdict if tag_type == "struct" else None,
        "bool_array": bool_array,
    }


def array_read_name(path: str, count: int) -> tuple[str, int | None]:
    """Append ``{count}`` (capped); returns (name, total if truncated else None)."""
    if count > MAX_ARRAY_ELEMENTS:
        return f"{path}{{{MAX_ARRAY_ELEMENTS}}}", count
    return f"{path}{{{count}}}", None


def read_many(driver: LogixDriver, names: list[str]) -> list[Tag]:
    """One multi-read; pycomm3 non-comm exceptions become per-tag error results."""
    if not names:
        return []
    try:
        raw = driver.read(*names)
    except PycommError as exc:
        if isinstance(exc, CommError):
            raise
        raw = [_read_one(driver, n) for n in names]
    return raw if isinstance(raw, list) else [raw]


def _read_one(driver: LogixDriver, name: str) -> Tag:
    try:
        res = driver.read(name)
    except PycommError as exc:
        if isinstance(exc, CommError):
            raise
        return Tag(name, None, None, str(exc))
    return res[0] if isinstance(res, list) else res


def matches_any(name: str, patterns: list[str]) -> bool:
    """Case-insensitive glob match of ``name`` against any of ``patterns``."""
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, p.strip().lower()) for p in patterns)


def members_of(
    tdict: Mapping[str, Any], patterns: list[str] | None = None
) -> list[tuple[str, Mapping[str, Any]]]:
    """Visible (non-hidden) members of a type dict, in declared order.

    ``patterns`` optionally keeps only members matching a case-insensitive glob.
    """
    internal = tdict.get("internal_tags") or {}
    names = tdict.get("attributes") or list(internal)
    return [
        (n, internal[n])
        for n in names
        if n in internal
        and not is_hidden_member(n)
        and (patterns is None or matches_any(n, patterns))
    ]


def describe_type(tdict: Mapping[str, Any]) -> dict[str, Any]:
    """get_data_type payload for a type dict."""
    members = []
    for name, info in members_of(tdict):
        dtype, dims = present_member(info)
        entry: dict[str, Any] = {"name": name, "data_type": dtype}
        if dims:
            entry["dimensions"] = dims
        if info.get("bit") is not None:
            entry["bit"] = info["bit"]
        members.append(entry)
    return {
        "name": tdict.get("name"),
        "members": members,
        "member_count": len(members),
    }


def expand_members(
    driver: LogixDriver,
    targets: list[tuple[str, Mapping[str, Any]]],
    depth: int,
    top_filter: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Read the members of each (path, type dict) target in batched multi-reads.

    Returns one dict per target: {value, member_errors, truncated, readable,
    total}. Struct members whose whole read fails are expanded again while
    depth > 1; nested errors use dotted keys. ``top_filter`` (glob patterns)
    limits the top-level members only; nested levels are unfiltered.
    """
    results = [
        {
            "value": {},
            "member_errors": {},
            "truncated": {},
            "readable": 0,
            "total": 0,
        }
        for _ in targets
    ]
    plan: list[tuple[int, str, str, Mapping[str, Any], int | None]] = []
    names: list[str] = []
    for i, (path, tdict) in enumerate(targets):
        for member, info in members_of(tdict, top_filter):
            mpath = f"{path}.{member}"
            array = info.get("array") or 0
            total = None
            if array:
                count = 32 * array if info.get("data_type_name") == "DWORD" else array
                read_name, total = array_read_name(mpath, count)
            else:
                read_name = mpath
            plan.append((i, member, mpath, info, total))
            names.append(read_name)
    reads = read_many(driver, names)
    nested: list[tuple[int, str, Mapping[str, Any], str]] = []
    for (i, member, mpath, info, total), res in zip(plan, reads, strict=True):
        out = results[i]
        if total is not None:
            out["truncated"][member] = total
        if not res.error:
            out["value"][member] = res.value
            out["readable"] += 1
            out["total"] += 1
        elif (
            depth > 1
            and info.get("tag_type") == "struct"
            and isinstance(info.get("data_type"), dict)
            and not info.get("array")
        ):
            nested.append((i, member, info["data_type"], mpath))
        else:
            out["member_errors"][member] = str(res.error)
            out["total"] += 1
    if nested:
        sub = expand_members(driver, [(p, t) for _, _, t, p in nested], depth - 1)
        for (i, member, _t, _p), s in zip(nested, sub, strict=True):
            out = results[i]
            out["value"][member] = s["value"]
            for k, v in s["truncated"].items():
                out["truncated"][f"{member}.{k}"] = v
            for k, v in s["member_errors"].items():
                out["member_errors"][f"{member}.{k}"] = v
            out["readable"] += s["readable"]
            out["total"] += s["total"]
    return results
