"""MCP tool definitions for reading live tag values from Logix controllers.

Each tool takes the ConnectionManager as its first argument (hidden from the model
by ``bind_manager``).
"""

from __future__ import annotations

import fnmatch
import functools
import inspect
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, get_type_hints

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pycomm3 import PycommError

from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.names import (
    PROGRAM_PREFIX,
    bare_name,
    program_of,
    resolve,
    split_base,
    suggest,
)
from logix_tag_mcp.values import to_jsonable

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


def _no_access(external_access: Any) -> bool:
    return external_access is None or str(external_access).strip().lower() == "none"


def controller_info(
    manager: ConnectionManager, host: str | None = None
) -> dict[str, Any]:
    """Identify the controller and summarize what is loaded in it.

    Returns name, product, vendor, revision, serial, keyswitch position, program
    names, task names, I/O module names, tag count and the controller clock (the
    clock value comes from pycomm3 and should be verified, see time_note).

    Args:
        manager: Connection manager.
        host: Controller address, e.g. '192.168.1.10' or '192.168.1.10/1' (slot 1).
            Defaults to LOGIX_TAG_MCP_HOST.

    Returns:
        Dict with controller identity, programs, tasks, modules, tag_count and time.
    """

    def _info(driver: Any) -> dict[str, Any]:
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
    host: str | None = None,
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
        host: Controller address; defaults to LOGIX_TAG_MCP_HOST.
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

    def _list(driver: Any) -> list[dict[str, Any]]:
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
            if want_type and str(tag.get("data_type_name", "")).lower() != want_type:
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
            dims = [d for d in (tag.get("dimensions") or []) if d]
            entry = _compact(
                {
                    "tag": full,
                    "name": bare,
                    "data_type": tag.get("data_type_name"),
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
    tags: list[str],
    program: str | None = None,
    host: str | None = None,
) -> list[dict[str, Any]]:
    """Read live values of one or more tags in a single batched request.

    Pass tag names exactly as l5x-mcp shows them: a bare program tag such as
    `Timer1.DN` together with `program="MainProgram"` is resolved to
    `Program:MainProgram.Timer1.DN` (program tag first, then controller tag). Already
    qualified names (`Program:MainProgram.Timer1`, `Local:1:I.Pt00.Data`) pass through.
    Members (`Tag.Member`), bits (`Tag.5`) and array elements (`Tag[3]`) work.
    Arrays: `Tag{10}` reads 10 elements from 0, `Tag[4]{10}` from index 4.
    Each tag succeeds or fails independently; check `error` per entry. Whole
    structs read as dicts; some types (AOI instances, axes, module I/O roots) are
    refused by the controller, so read their members instead.

    Args:
        manager: Connection manager.
        tags: Tag names to read (max 500 per call).
        program: Program scope used to resolve bare names (case-insensitive).
        host: Controller address; defaults to LOGIX_TAG_MCP_HOST.

    Returns:
        List, in request order, of {tag (as given), resolved (only if different),
        value, data_type, error, suggestions (not-found only), hint}. Null keys
        are omitted.
    """
    if not tags:
        raise LogixTagError("`tags` must be a non-empty list of tag names.")
    if len(tags) > MAX_READ_TAGS:
        raise LogixTagError(
            f"Too many tags in one call ({len(tags)}); the limit is {MAX_READ_TAGS}. "
            "Split the request."
        )

    def _read(driver: Any) -> list[dict[str, Any]]:
        known = driver.tags
        resolved = [resolve(t, program, known) for t in tags]
        try:
            raw = driver.read(*resolved)
        except PycommError as exc:
            if _is_comm_error(exc):
                raise
            raw = [_read_one(driver, name) for name in resolved]
        if not isinstance(raw, list):
            raw = [raw]
        out: list[dict[str, Any]] = []
        for given, full, res in zip(tags, resolved, raw, strict=True):
            error = res.error
            entry: dict[str, Any] = {"tag": given}
            if full != given:
                entry["resolved"] = full
            if error:
                entry["error"] = str(error)
                if "doesn't exist" in str(error).lower():
                    found = suggest(given, known)
                    if found:
                        entry["suggestions"] = found
                    entry["hint"] = NOT_FOUND_HINT
                base, _ = split_base(full)
                info = known.get(base)
                if info is not None and _no_access(info.get("external_access")):
                    entry["hint"] = (
                        "This tag's External Access is None, so it is not "
                        "readable over the network."
                    )
            else:
                entry["value"] = to_jsonable(res.value)
            if res.type:
                entry["data_type"] = res.type
            out.append(entry)
        return out

    return manager.run(host, _read)


def _is_comm_error(exc: Exception) -> bool:
    from pycomm3 import CommError

    return isinstance(exc, CommError)


def _read_one(driver: Any, name: str) -> Any:
    """Read a single tag, turning pycomm3 exceptions into an error result."""
    from pycomm3 import Tag

    try:
        res = driver.read(name)
    except PycommError as exc:
        if _is_comm_error(exc):
            raise
        return Tag(name, None, None, str(exc))
    return res[0] if isinstance(res, list) else res


def refresh_tag_list(
    manager: ConnectionManager, host: str | None = None
) -> dict[str, Any]:
    """Re-upload the controller's tag list and data types.

    Call after a program download or online edit adds, removes or retypes tags.

    Args:
        manager: Connection manager.
        host: Controller address; defaults to LOGIX_TAG_MCP_HOST.

    Returns:
        Dict with host and the new tag_count.
    """
    count = manager.refresh(host)
    return {"host": manager.resolve_host(host), "tag_count": count}


TOOLS: list[Callable[..., Any]] = [
    controller_info,
    list_tags,
    read_tags,
    refresh_tag_list,
]

_READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)


def _compact_json(result: Any) -> str:
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False)


def bind_manager(
    fn: Callable[..., Any], manager: ConnectionManager
) -> Callable[..., Any]:
    """Wrap ``fn(manager, ...)`` as ``tool(...)`` returning compact JSON text."""
    hints = get_type_hints(fn)
    sig = inspect.signature(fn)
    params = list(sig.parameters.values())
    if not params or params[0].name != "manager":
        raise TypeError(f"{fn.__name__} must take `manager` as its first parameter")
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
        if stripped.startswith("manager:"):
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
    server: MCPServer, manager: ConnectionManager, config: Config
) -> None:
    """Register the read tools.

    Write tools (config.enable_writes) come in a later step.
    """
    for fn in TOOLS:
        server.add_tool(bind_manager(fn, manager), annotations=_READ_ONLY)
