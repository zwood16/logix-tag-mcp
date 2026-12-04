"""MCP tool definitions for reading live tag values from Logix controllers.

Each tool takes the ConnectionManager as its first argument (hidden from the model
by ``bind_manager``).
"""

from __future__ import annotations

import difflib
import fnmatch
import functools
import inspect
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, get_type_hints

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.logger import (
    DEFAULT_MAX_DURATION_S,
    LoggerRegistry,
    export_csv,
    logger_data,
    logger_summary,
    run_sample,
)
from logix_tag_mcp.names import (
    PROGRAM_PREFIX,
    bare_name,
    program_of,
    resolve,
    split_base,
    suggest,
)
from logix_tag_mcp.structs import (
    MAX_DEPTH,
    array_read_name,
    describe_type,
    expand_members,
    matches_any,
    members_of,
    present_tag,
    read_many,
    type_at,
)
from logix_tag_mcp.values import to_jsonable
from logix_tag_mcp.writes import write_tag

if TYPE_CHECKING:
    from pycomm3 import LogixDriver

MAX_LIST_LIMIT = 1000
NOT_FOUND_HINT = (
    "Not in the controller's online tag list. Check the name and `program`. Tags "
    "whose External Access is None are never listed online, so they also show up "
    "as missing (l5x-mcp shows a tag's external_access)."
)
MAX_READ_TAGS = 500
TIME_NOTE = (
    "controller_clock is the controller's raw wall clock (CIP UTC microseconds) shown "
    "without any timezone conversion. Many controllers have this clock set to local "
    "time, so treat it as the time the controller itself uses for timestamps."
)


def _is_hidden(full_name: str) -> bool:
    return full_name.startswith("__") or full_name.startswith("Cxn:")


def _is_module_io(full_name: str) -> bool:
    return not full_name.startswith(PROGRAM_PREFIX) and ":" in full_name


def _compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _no_access(external_access: str | None) -> bool:
    return external_access is None or str(external_access).strip().lower() == "none"


def controller_info(manager: ConnectionManager, host: str) -> dict[str, Any]:
    """Identify the controller and summarize what is loaded in it.

    Returns name, product, vendor, revision, serial, keyswitch position, program
    names, task names, I/O module names, tag count and the controller clock (the
    clock value comes from pycomm3 and should be verified, see time_note).

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.

    Returns:
        Dict with controller identity, programs, tasks, modules, tag_count and time.
    """

    def _info(driver: LogixDriver) -> dict[str, Any]:
        info = driver.info
        rev = info.get("revision") or {}
        modules = info.get("modules") or {}
        result: dict[str, Any] = {
            "host": manager.resolve_host(host),
            "name": info.get("name"),
            "product_name": (info.get("product_name") or "").strip() or None,
            "vendor": info.get("vendor"),
            "product_type": info.get("product_type"),
            "revision": f"{rev.get('major')}.{rev.get('minor')}" if rev else None,
            "serial": info.get("serial"),
            "keyswitch": info.get("keyswitch"),
            "programs": list(info.get("programs") or []),
            "tasks": list(info.get("tasks") or []),
            "module_count": len(modules),
            "modules": list(modules),
            "tag_count": len(driver.tags),
        }
        plc_time = driver.get_plc_time()
        value = getattr(plc_time, "value", None)
        if isinstance(value, dict):
            micros = value.get("microseconds")
            clock = (
                (datetime(1970, 1, 1) + timedelta(microseconds=micros)).isoformat()
                if isinstance(micros, int)
                else None
            )
            result["time"] = {"controller_clock": clock, "microseconds": micros}
        else:
            result["time"] = {
                "error": getattr(plc_time, "error", None) or "unavailable"
            }
        result["time_note"] = TIME_NOTE
        return result

    return to_jsonable(manager.run(host, _info))


def list_tags(
    manager: ConnectionManager,
    host: str,
    filter: str | None = None,
    program: str | None = None,
    data_type: str | None = None,
    include_module_io: bool = True,
    offset: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    """List tags from the controller's uploaded tag list (paginated).

    Each entry's `tag` is the full online name and can be passed straight to
    read_tags. `name` is the bare name as l5x-mcp shows it and `program` is the
    owning program (null for controller scope), so tags found here can be matched
    to l5x-mcp output. Hidden internal tags (`__*`, `Cxn:*`) are excluded.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        filter: Case-insensitive substring of the tag name, or a glob if it contains
            any of `*?[`.
        program: Only this program's tags (case-insensitive). Use "controller" for
            controller-scope tags only.
        data_type: Only tags of this data type name (case-insensitive), e.g. "TIMER".
        include_module_io: Include module I/O tags such as `Local:1:I` (default true).
        offset: Number of matching tags to skip.
        limit: Max tags to return (default 200, capped at 1000).

    Returns:
        Dict with total (matches), offset, limit, next_offset (only if more) and
        tags: list of {tag, name, program, data_type, dimensions (arrays only),
        tag_type, external_access, alias (only if true)}.
    """
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    offset = max(0, int(offset))
    use_glob = bool(filter) and any(c in filter for c in "*?[")
    needle = (filter or "").lower()
    want_program = (program or "").strip().lower()
    if want_program.startswith(PROGRAM_PREFIX.lower()):
        want_program = want_program[len(PROGRAM_PREFIX) :]
    want_type = (data_type or "").strip().lower()

    def _list(driver: LogixDriver) -> list[dict[str, Any]]:
        matches: list[dict[str, Any]] = []
        for full in sorted(driver.tags, key=str.lower):
            if _is_hidden(full):
                continue
            tag = driver.tags[full]
            prog = program_of(full)
            if want_program == "controller":
                if prog is not None:
                    continue
            elif want_program and (prog or "").lower() != want_program:
                continue
            if not include_module_io and _is_module_io(full):
                continue
            if want_type and str(present_tag(tag)[0]).lower() != want_type:
                continue
            bare = bare_name(full)
            if filter:
                if use_glob:
                    if not (
                        fnmatch.fnmatchcase(bare.lower(), needle)
                        or fnmatch.fnmatchcase(full.lower(), needle)
                    ):
                        continue
                elif needle not in full.lower():
                    continue
            dtype, dims = present_tag(tag)
            entry = _compact(
                {
                    "tag": full,
                    "name": bare,
                    "data_type": dtype,
                    "dimensions": dims or None,
                    "tag_type": tag.get("tag_type"),
                    "external_access": tag.get("external_access"),
                    "alias": True if tag.get("alias") else None,
                }
            )
            entry["program"] = prog
            matches.append(entry)
        return matches

    matches = manager.run(host, _list)
    page = matches[offset : offset + limit]
    result: dict[str, Any] = {"total": len(matches), "offset": offset, "limit": limit}
    if offset + limit < len(matches):
        result["next_offset"] = offset + limit
    result["tags"] = page
    return to_jsonable(result)


def read_tags(
    manager: ConnectionManager,
    host: str,
    tags: list[str],
    program: str | None = None,
) -> list[dict[str, Any]]:
    """Read live values of one or more tags in a single batched request.

    Pass tag names exactly as l5x-mcp shows them: a bare program tag such as
    `Timer1.DN` together with `program="MainProgram"` is resolved to
    `Program:MainProgram.Timer1.DN` (program tag first, then controller tag). Already
    qualified names (`Program:MainProgram.Timer1`, `Local:1:I.Pt00.Data`) pass through.
    Members (`Tag.Member`), bits (`Tag.5`) and array elements (`Tag[3]`) work.
    Arrays: a bare array name reads the whole array (capped at 1000 elements; the
    entry then has truncated=true and total_elements). `Tag{10}` reads 10 elements
    from 0, `Tag[4]{10}` from index 4. A BOOL array (declared BOOL[32], stored as
    DWORD) reads as a list of bits; `Tag[5]` is bit 5.
    Each tag succeeds or fails independently; check `error` per entry. Whole structs
    read as dicts. Some types (AOI instances, axes, module I/O roots like
    `Local:1:I`) are refused by the controller with "Permission denied"; those are
    re-read automatically member by member (method="members", with member_errors
    for unreadable members and readable/total counts). Use read_struct for deeper
    expansion.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        tags: Tag names to read (max 500 per call).
        program: Program scope used to resolve bare names (case-insensitive).

    Returns:
        List, in request order, of {tag (as given), resolved (only if different),
        value, data_type, error, suggestions (not-found only), hint, method,
        member_errors, readable, total, truncated}. Null keys are omitted.
    """
    if not tags:
        raise LogixTagError("`tags` must be a non-empty list of tag names.")
    if len(tags) > MAX_READ_TAGS:
        raise LogixTagError(
            f"Too many tags in one call ({len(tags)}); the limit is {MAX_READ_TAGS}. "
            "Split the request."
        )
    return manager.run(host, lambda driver: _read_entries(driver, tags, program))


def _read_entries(
    driver: LogixDriver, tags: list[str], program: str | None
) -> list[dict[str, Any]]:
    known = driver.tags
    resolved = [resolve(t, program, known) for t in tags]
    names: list[str] = []
    extra: list[dict[str, Any]] = []
    for full in resolved:
        info = type_at(full, known)
        meta: dict[str, Any] = {"info": info}
        if info and info["count"]:
            name, total = array_read_name(full, info["count"])
            meta["total"] = total
            names.append(name)
        else:
            names.append(full)
        extra.append(meta)
    raw = read_many(driver, names)
    out: list[dict[str, Any]] = []
    fallback: list[int] = []
    for idx, (given, full, res) in enumerate(zip(tags, resolved, raw, strict=True)):
        error = res.error
        entry: dict[str, Any] = {"tag": given}
        if full != given:
            entry["resolved"] = full
        info = extra[idx]["info"]
        if error:
            entry["error"] = str(error)
            if "doesn't exist" in str(error).lower():
                found = suggest(given, known)
                if found:
                    entry["suggestions"] = found
                entry["hint"] = NOT_FOUND_HINT
            base, _ = split_base(full)
            tinfo = known.get(base)
            if tinfo is not None and _no_access(tinfo.get("external_access")):
                entry["hint"] = (
                    "This tag's External Access is None, so it is not "
                    "readable over the network."
                )
            if (
                "permission denied" in str(error).lower()
                and info
                and info["type"] is not None
                and not info["count"]
            ):
                fallback.append(idx)
        else:
            entry["value"] = to_jsonable(res.value)
            if extra[idx].get("total"):
                entry["truncated"] = True
                entry["total_elements"] = extra[idx]["total"]
        dtype = res.type or (info["data_type"] if info and error is None else None)
        if dtype:
            entry["data_type"] = dtype
        out.append(entry)
    if fallback:
        expanded = expand_members(
            driver,
            [(resolved[i], extra[i]["info"]["type"]) for i in fallback],
            1,
        )
        for i, result in zip(fallback, expanded, strict=True):
            for key in ("error", "hint", "suggestions"):
                out[i].pop(key, None)
            out[i]["data_type"] = extra[i]["info"]["data_type"]
            out[i].update(_members_payload(result))
    return out


def _members_payload(result: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "method": "members",
        "value": to_jsonable(result["value"]),
    }
    if result["member_errors"]:
        payload["member_errors"] = result["member_errors"]
    if result["truncated"]:
        payload["truncated"] = result["truncated"]
    payload["readable"] = result["readable"]
    payload["total"] = result["total"]
    return payload


def read_struct(
    manager: ConnectionManager,
    host: str,
    tag: str,
    program: str | None = None,
    depth: int = 1,
    members: list[str] | None = None,
) -> dict[str, Any]:
    """Read a struct tag, expanding it member by member if it can't be read whole.

    Tries a whole read first (works for plain UDTs and TIMERs: method="whole").
    AOI instances, axes and module I/O roots are refused by the controller, so they
    are expanded: every non-hidden member is read in batched requests
    (method="members"). Members that can't be read (AOI local tags, module `Pad`)
    are listed in member_errors. With depth > 1, struct members that also can't be
    read whole are expanded again (nested dicts; nested error keys are dotted).
    Large types are big: an axis has ~850 members (~34k characters of output), so
    for big types call get_data_type first and/or pass `members` to select a few.
    If `tag` is not a struct it is read normally.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        tag: Tag name, bare (with `program`) or full, e.g. `Local:1:I`.
        program: Program scope used to resolve a bare name (case-insensitive).
        depth: Member nesting depth to expand on failure (1-3, default 1).
        members: Case-insensitive glob patterns for top-level member names, e.g.
            ["*Position*", "*Fault*"]. Only matching members are read/returned
            (`total` counts only those). Nested levels are not filtered.

    Returns:
        {tag, resolved (if different), data_type, method, value} plus, for
        method="members", member_errors, readable and total.
    """
    depth = max(1, min(int(depth), MAX_DEPTH))

    def _run(driver: LogixDriver) -> dict[str, Any]:
        known = driver.tags
        full = resolve(tag, program, known)
        info = type_at(full, known)
        if info is None or info["type"] is None or info["count"]:
            return _read_entries(driver, [tag], program)[0]
        if members is not None and not members_of(info["type"], members):
            names = [n for n, _ in members_of(info["type"])]
            shown = ", ".join(names[:20]) + (", ..." if len(names) > 20 else "")
            raise LogixTagError(
                f"No member of {info['data_type']} matches {members}. Members "
                f"({len(names)}): {shown}. Use get_data_type for the full list."
            )
        res = read_many(driver, [full])[0]
        out: dict[str, Any] = {"tag": tag}
        if full != tag:
            out["resolved"] = full
        out["data_type"] = info["data_type"]
        if not res.error:
            out["method"] = "whole"
            value = res.value
            if members is not None and isinstance(value, dict):
                value = {k: v for k, v in value.items() if matches_any(k, members)}
            out["value"] = to_jsonable(value)
            return out
        result = expand_members(driver, [(full, info["type"])], depth, members)[0]
        out.update(_members_payload(result))
        return out

    return manager.run(host, _run)


def get_data_type(manager: ConnectionManager, host: str, name: str) -> dict[str, Any]:
    """List the members of a data type (UDT, AOI, module or built-in struct).

    Case-insensitive lookup in the controller's uploaded data types. BOOL arrays
    declared as BOOL[n] are shown as BOOL with dimensions [32*k]. Hidden members
    (`__*`) are omitted. Note for AOIs: the type lists all members, but local tags
    may not be readable online; only parameters with External Access can be read.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        name: Data type name, e.g. `TIMER`.

    Returns:
        {name, members: [{name, data_type, dimensions (arrays only), bit (packed
        BOOLs only)}], member_count}. Unknown names raise an error with suggestions.
    """

    def _get(driver: LogixDriver) -> dict[str, Any]:
        types = driver.data_types
        wanted = name.strip().lower()
        for key, tdict in types.items():
            if key.lower() == wanted:
                return describe_type(tdict)
        close = difflib.get_close_matches(name.strip(), list(types), n=5, cutoff=0.5)
        close += [k for k in types if wanted in k.lower() and k not in close][
            : 5 - len(close)
        ]
        hint = f" Close matches: {', '.join(close)}." if close else ""
        raise LogixTagError(f"Data type {name!r} not found.{hint}")

    return to_jsonable(manager.run(host, _get))


def refresh_tag_list(manager: ConnectionManager, host: str) -> dict[str, Any]:
    """Re-upload the controller's tag list and data types.

    Call after a program download or online edit adds, removes or retypes tags.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.

    Returns:
        Dict with host and the new tag_count.
    """
    count = manager.refresh(host)
    return {"host": manager.resolve_host(host), "tag_count": count}


def sample_tags(
    manager: ConnectionManager,
    host: str,
    tags: list[str],
    program: str | None = None,
    duration_s: float = 5,
    interval_ms: float = 100,
    deadband: float = 0,
) -> dict[str, Any]:
    """Capture tag changes for a few seconds (blocks until done).

    Polls the tags every `interval_ms` for `duration_s` and returns only the
    changes, with timestamps in seconds since the start. Use it to see whether
    values move and how fast. For longer captures use start_logger. Tags that
    error or can't be read whole (AOI/axis/module structs) are returned in
    `rejected`; sample their members instead. Names work as in read_tags (bare
    names plus `program`). Keys in the output are the names you gave.

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        tags: Tag names (max 100).
        program: Program scope for bare names (case-insensitive).
        duration_s: Capture length, max 30 s.
        interval_ms: Poll interval, min 50 ms.
        deadband: For numeric scalars, a change counts only if it exceeds this
            amount versus the last recorded value (use on noisy REALs).

    Returns:
        {start, duration_s, samples, interval_ms_actual, initial, changes: [{t,
        tag, value}] (max 2000, changes_truncated if cut), final, change_counts,
        errors, rejected}.
    """
    return run_sample(manager, host, program, tags, duration_s, interval_ms, deadband)


def start_logger(
    registry: LoggerRegistry,
    host: str,
    tags: list[str],
    program: str | None = None,
    interval_ms: float = 100,
    mode: str = "on_change",
    deadband: float = 0,
    name: str | None = None,
    max_duration_s: float = DEFAULT_MAX_DURATION_S,
    max_samples: int | None = None,
) -> dict[str, Any]:
    """Start a background logger that records tag values to a JSONL file.

    The logger polls on its own connection and keeps running in the background
    until stop_logger, max_duration_s (default 3600, max 86400) or max_samples.
    Tags that error or can't be read whole are returned in `rejected` (log their
    members instead). Max 100 tags per logger, 5 running loggers, interval >= 50 ms.
    Modes: "on_change" (default; first row has all tags, later rows only changed
    tags) or "every_sample" (every row has all tags). Use `deadband` on noisy
    REAL tags. Afterwards prefer get_logger_summary over reading raw data; use
    export_logger_csv to produce a CSV for people.

    Args:
        registry: Logger registry.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' for a
            backplane slot.
        tags: Tag names (bare names plus `program`, or full names).
        program: Program scope for bare names (case-insensitive).
        interval_ms: Poll interval, min 50 ms.
        mode: "on_change" or "every_sample".
        deadband: Numeric-scalar change threshold (on_change mode).
        name: Optional label used in the file name.
        max_duration_s: Stop automatically after this many seconds.
        max_samples: Optional automatic stop after this many polls.

    Returns:
        {id, file, tags (given -> resolved), rejected, interval_ms, mode,
        max_duration_s}.
    """
    return registry.start(
        tags,
        program,
        host,
        interval_ms,
        mode,
        deadband,
        name,
        max_duration_s,
        max_samples,
    )


def list_loggers(registry: LoggerRegistry) -> list[dict[str, Any]]:
    """List loggers started in this server session (stopped ones stay listed).

    Args:
        registry: Logger registry.

    Returns:
        List of {id, name, host, status (running|reconnecting|stopped|error), tags,
        samples, rows, overruns, started, stopped, stop_reason, last_error, file}.
    """
    return registry.list()


def get_logger_data(
    registry: LoggerRegistry,
    id: str,
    since_s: float | None = None,
    until_s: float | None = None,
    tags: list[str] | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Read raw rows and events from a logger's file (paginated).

    Prefer get_logger_summary unless you need individual values. Rows are
    {t, s (seconds since start), v: {tag: value}}; events have a `type`
    (tag_error, tag_ok, comm_error, comm_restored). Keys are the tag names as
    given to start_logger.

    Args:
        registry: Logger registry.
        id: Logger id, e.g. "log1".
        since_s: Only rows at or after this many seconds since start.
        until_s: Only rows at or before this.
        tags: Only rows containing any of these tags (v is filtered to them).
        limit: Max rows (default 200, max 1000).
        offset: Rows to skip.

    Returns:
        {id, header, total, offset, limit, next_offset (if more), rows}.
    """
    return logger_data(registry.get(id), since_s, until_s, tags, limit, offset)


def get_logger_summary(
    registry: LoggerRegistry, id: str, tags: list[str] | None = None
) -> dict[str, Any]:
    """Summarize a logger's data: the best way to analyze a log.

    Overall: samples, rows, duration, actual interval, overruns, comm outages and
    status. Per tag: numeric (first, last, min, max, time-weighted mean, changes),
    bool (rising, falling, time_true_s, time_false_s, last_change_s), or other
    (first, last, changes, up to 50 distinct values), plus error counts. Works
    while the logger is still running.

    Args:
        registry: Logger registry.
        id: Logger id, e.g. "log1".
        tags: Limit the per-tag summary to these tags (as given to start_logger).

    Returns:
        Summary dict.
    """
    return logger_summary(registry.get(id), tags)


def export_logger_csv(registry: LoggerRegistry, id: str) -> dict[str, Any]:
    """Write a CSV of a logger's data next to its JSONL file, for humans.

    Wide format: columns time, s, then one per tag (in logged order); one row per
    data row, values forward-filled; bools are 1/0 and lists/dicts JSON strings.
    Event rows are skipped. Overwrites an earlier export of the same logger.

    Args:
        registry: Logger registry.
        id: Logger id, e.g. "log1".

    Returns:
        {file, rows, columns}.
    """
    return export_csv(registry.get(id))


def stop_logger(registry: LoggerRegistry, id: str) -> dict[str, Any]:
    """Stop a logger and flush its file. Stopping a stopped logger is harmless.

    Args:
        registry: Logger registry.
        id: Logger id, e.g. "log1".

    Returns:
        The logger's final status (same fields as list_loggers).
    """
    logger = registry.get(id)
    logger.stop("requested")
    return logger.info()


TOOLS: list[Callable[..., Any]] = [
    controller_info,
    list_tags,
    read_tags,
    read_struct,
    get_data_type,
    refresh_tag_list,
    sample_tags,
]

_READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
# Writes local files only; never writes to the PLC.
_LOCAL_WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, openWorldHint=True
)

# Changes live controller state; only registered when writes are enabled.
_PLC_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)

REGISTRY_READ_TOOLS: list[Callable[..., Any]] = [
    list_loggers,
    get_logger_data,
    get_logger_summary,
]
REGISTRY_WRITE_TOOLS: list[Callable[..., Any]] = [
    start_logger,
    stop_logger,
    export_logger_csv,
]


def _compact_json(result: Any) -> str:
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False)


def bind_manager(
    fn: Callable[..., Any], manager: ConnectionManager | LoggerRegistry
) -> Callable[..., Any]:
    """Wrap ``fn(manager, ...)`` as ``tool(...)`` returning compact JSON text.

    The first parameter (`manager` or `registry`) is bound and hidden from the model.
    """
    hints = get_type_hints(fn)
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if not params or params[0].name not in ("manager", "registry"):
        raise TypeError(
            f"{fn.__name__} must take `manager` or `registry` as its first parameter"
        )
    params = [p.replace(annotation=hints.get(p.name, p.annotation)) for p in params[1:]]

    @functools.wraps(fn)
    def tool(**kwargs: Any) -> str:
        try:
            result = fn(manager, **kwargs)
        except LogixTagError as exc:
            raise ToolError(str(exc)) from exc
        return _compact_json(result)

    tool.__signature__ = sig.replace(parameters=params, return_annotation=str)  # type: ignore[attr-defined]
    tool.__doc__ = _strip_manager_doc(inspect.getdoc(fn) or "")
    return tool


def _strip_manager_doc(doc: str) -> str:
    out: list[str] = []
    skipping = False
    indent = 0
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped.startswith(("manager:", "registry:")):
            indent = len(line) - len(line.lstrip())
            skipping = True
            continue
        if skipping:
            if stripped and len(line) - len(line.lstrip()) > indent:
                continue
            skipping = False
        out.append(line)
    return "\n".join(out)


def register_tools(
    server: MCPServer,
    manager: ConnectionManager,
    config: Config,
    registry: LoggerRegistry | None = None,
) -> None:
    """Register the read, sampling and logger tools.

    ``write_tag`` is registered only when ``config.enable_writes`` is true.

    Args:
        server: MCP server.
        manager: Connection manager for the read tools.
        config: Server configuration.
        registry: Logger registry (created from config if omitted).
    """
    registry = registry or LoggerRegistry(config)
    for fn in TOOLS:
        server.add_tool(bind_manager(fn, manager), annotations=_READ_ONLY)
    for fn in REGISTRY_READ_TOOLS:
        server.add_tool(bind_manager(fn, registry), annotations=_READ_ONLY)
    for fn in REGISTRY_WRITE_TOOLS:
        server.add_tool(bind_manager(fn, registry), annotations=_LOCAL_WRITE)
    if config.enable_writes:
        server.add_tool(bind_manager(write_tag, manager), annotations=_PLC_WRITE)
