"""Tag sampling and background JSONL loggers."""

from __future__ import annotations

import csv
import json
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from logix_tag_mcp.config import Config
from logix_tag_mcp.connection import ConnectionManager, LogixTagError
from logix_tag_mcp.structs import array_read_name, read_many, type_at
from logix_tag_mcp.values import to_jsonable

if TYPE_CHECKING:
    from pycomm3 import LogixDriver

MIN_INTERVAL_MS = 50
MAX_TAGS = 100
MAX_RUNNING_LOGGERS = 5
DEFAULT_MAX_DURATION_S = 3600
HARD_MAX_DURATION_S = 86400
MAX_SAMPLE_DURATION_S = 30
MAX_SAMPLE_CHANGES = 2000
RING_SIZE = 10000
DOWN_RETRY_S = 2.0
FORMAT_VERSION = 1
MAX_DISTINCT = 50


@dataclass(frozen=True)
class Clock:
    """Injectable time source so tests run without real sleeping."""

    now: Callable[[], float] = time.monotonic
    wall: Callable[[], datetime] = lambda: datetime.now().astimezone()
    # wait(event, seconds) -> True if the event was set before the time elapsed
    wait: Callable[[threading.Event, float], bool] = lambda ev, dt: ev.wait(dt)


CLOCK = Clock()


def _is_num(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


def _s(seconds: float) -> float:
    return round(seconds, 3)


class Sampler:
    """Resolved tag set plus per-cycle read and change detection."""

    def __init__(
        self,
        manager: ConnectionManager,
        host: str | None,
        program: str | None,
        tags: list[str],
        deadband: float = 0.0,
    ) -> None:
        """Create a sampler; call ``prepare`` before sampling.

        Args:
            manager: Connection manager used for all reads.
            host: Controller address, or None for the configured default.
            program: Program name used to resolve bare tag names.
            tags: Requested tag names (duplicates are dropped).
            deadband: Minimum absolute change for numeric values to count as changed.
        """
        self.manager = manager
        self.host = host
        self.program = program
        self.requested = list(dict.fromkeys(tags))
        self.deadband = abs(float(deadband or 0))
        self.tags_map: dict[str, str] = {}
        self.rejected: list[dict[str, str]] = []
        self._read_names: list[str] = []
        self._order: list[str] = []
        self._last: dict[str, Any] = {}
        self._in_error: set[str] = set()

    def prepare(self) -> None:
        """Validate with one read; reject tags that error or need member fallback."""
        from logix_tag_mcp.tools import _read_entries

        if not self.requested:
            raise LogixTagError("`tags` must be a non-empty list of tag names.")
        if len(self.requested) > MAX_TAGS:
            raise LogixTagError(
                f"Too many tags ({len(self.requested)}); the limit is {MAX_TAGS}."
            )

        def _prep(driver: LogixDriver) -> None:
            entries = _read_entries(driver, self.requested, self.program)
            for given, entry in zip(self.requested, entries, strict=True):
                if entry.get("error") or entry.get("method") == "members":
                    self.rejected.append(
                        {
                            "tag": given,
                            "error": entry.get("error")
                            or "Cannot be read whole (controller refuses it); "
                            "log its members instead.",
                        }
                    )
                    continue
                resolved = entry.get("resolved", given)
                info = type_at(resolved, driver.tags)
                name = resolved
                if info and info["count"]:
                    name, _ = array_read_name(resolved, info["count"])
                self.tags_map[given] = resolved
                self._order.append(given)
                self._read_names.append(name)

        self.manager.run(self.host, _prep)
        if not self._order:
            detail = "; ".join(f"{r['tag']}: {r['error']}" for r in self.rejected)
            raise LogixTagError(f"None of the tags can be sampled. {detail}")

    def cycle(self) -> list[Any]:
        """Read all prepared tags once.

        Returns:
            One pycomm3 result per prepared tag, in order.

        Raises:
            LogixTagError: On a bad host or communication failure.
        """
        return self.manager.run(
            self.host, lambda driver: read_many(driver, self._read_names)
        )

    def _differs(self, old: Any, new: Any) -> bool:
        """Return whether two values differ, honoring the deadband for numbers."""
        if self.deadband and _is_num(old) and _is_num(new):
            return abs(new - old) > self.deadband
        return old != new or isinstance(old, bool) != isinstance(new, bool)

    def process(
        self, results: list[Any]
    ) -> tuple[list[tuple[str, str, str | None]], dict[str, Any], dict[str, Any]]:
        """Return (events, changed values, current values) for one cycle."""
        events: list[tuple[str, str, str | None]] = []
        changed: dict[str, Any] = {}
        current: dict[str, Any] = {}
        for given, res in zip(self._order, results, strict=True):
            if res.error:
                if given not in self._in_error:
                    self._in_error.add(given)
                    events.append(("tag_error", given, str(res.error)))
                continue
            value = to_jsonable(res.value)
            force = given in self._in_error
            if force:
                self._in_error.discard(given)
                events.append(("tag_ok", given, None))
            current[given] = value
            if (
                force
                or given not in self._last
                or self._differs(self._last[given], value)
            ):
                changed[given] = value
                self._last[given] = value
        return events, changed, current


def run_sample(
    manager: ConnectionManager,
    host: str | None,
    program: str | None,
    tags: list[str],
    duration_s: float,
    interval_ms: float,
    deadband: float,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Synchronous capture used by the sample_tags tool."""
    clock = clock or CLOCK
    duration_s = max(0.0, min(float(duration_s), MAX_SAMPLE_DURATION_S))
    interval_ms = max(float(interval_ms), MIN_INTERVAL_MS)
    interval = interval_ms / 1000
    sampler = Sampler(manager, host, program, tags, deadband)
    sampler.prepare()
    never = threading.Event()
    wall_start = clock.wall()
    start = clock.now()
    initial: dict[str, Any] = {}
    final: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    truncated = False
    times: list[float] = []
    k = 0
    while True:
        delay = start + k * interval - clock.now()
        if delay > 1e-9:
            clock.wait(never, delay)
            continue
        results = sampler.cycle()
        t = clock.now() - start
        times.append(t)
        events, changed, current = sampler.process(results)
        final.update(current)
        for kind, tag, err in events:
            if kind == "tag_error":
                errors.append({"t": _s(t), "tag": tag, "error": err})
        if len(times) == 1:
            initial = dict(changed)
        else:
            for tag, value in changed.items():
                counts[tag] = counts.get(tag, 0) + 1
                if len(changes) < MAX_SAMPLE_CHANGES:
                    changes.append({"t": _s(t), "tag": tag, "value": value})
                else:
                    truncated = True
        now = clock.now()
        k += 1
        if start + k * interval < now - 1e-9:
            k = math.floor((now - start) / interval) + 1
        if (now - start) >= duration_s or k * interval > duration_s + 1e-9:
            break
    result: dict[str, Any] = {
        "start": _iso(wall_start),
        "duration_s": duration_s,
        "samples": len(times),
        "interval_ms_actual": (
            _s((times[-1] - times[0]) / (len(times) - 1) * 1000)
            if len(times) > 1
            else None
        ),
        "initial": initial,
        "changes": changes,
        "final": final,
        "change_counts": counts,
    }
    if truncated:
        result["changes_truncated"] = True
    if errors:
        result["errors"] = errors
    if sampler.rejected:
        result["rejected"] = sampler.rejected
    return result


def _sanitize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")[:50]


class Logger:
    """One background logger: own thread, own connection manager, one JSONL file."""

    def __init__(
        self,
        logger_id: str,
        name: str | None,
        manager: ConnectionManager,
        host: str | None,
        sampler: Sampler,
        path: Path,
        interval_ms: float,
        mode: str,
        max_duration_s: float,
        max_samples: int | None,
        clock: Clock,
    ) -> None:
        """Create a logger; call ``open`` and then ``start_thread`` to run it.

        Args:
            logger_id: Identifier such as ``log1``.
            name: Optional user label.
            manager: Connection manager owned by this logger.
            host: Controller address, or None for the configured default.
            sampler: Prepared sampler.
            path: JSONL output file.
            interval_ms: Sampling interval in milliseconds.
            mode: ``on_change`` or ``every_sample``.
            max_duration_s: Stop after this many seconds.
            max_samples: Stop after this many samples, or None for no limit.
            clock: Time source.
        """
        self.id = logger_id
        self.name = name
        self.manager = manager
        self.host = manager.resolve_host(host)
        self.sampler = sampler
        self.path = path
        self.interval_ms = interval_ms
        self.interval = interval_ms / 1000
        self.mode = mode
        self.max_duration_s = max_duration_s
        self.max_samples = max_samples
        self.clock = clock
        self.status = "running"
        self.samples = 0
        self.rows = 0
        self.overruns = 0
        self.first_sample_s: float | None = None
        self.last_sample_s: float | None = None
        self.stop_reason: str | None = None
        self.last_error: str | None = None
        self.started: str | None = None
        self.stopped: str | None = None
        self.recent: deque[dict[str, Any]] = deque(maxlen=RING_SIZE)
        self._stop = threading.Event()
        self._stop_reason: str | None = None
        self._wlock = threading.Lock()
        self._finished = False
        self._thread: threading.Thread | None = None
        self._file: Any = None
        self._wall_start: datetime | None = None
        self._start = 0.0

    # -- file output -----------------------------------------------------
    def _write(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        with self._wlock:
            if self._file is None:
                return
            self._file.write(line + "\n")
            self._file.flush()
            self.recent.append(obj)

    def _stamp(self, elapsed: float) -> dict[str, Any]:
        assert self._wall_start is not None
        return {
            "t": _iso(self._wall_start + timedelta(seconds=elapsed)),
            "s": _s(elapsed),
        }

    def open(self) -> None:
        """Create the file, write the header and fix the start time."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("w", encoding="utf-8")
        self._wall_start = self.clock.wall()
        self._start = self.clock.now()
        self.started = _iso(self._wall_start)
        self._write(
            {
                "type": "header",
                "id": self.id,
                "name": self.name,
                "host": self.host,
                "tags": self.sampler.tags_map,
                "interval_ms": self.interval_ms,
                "mode": self.mode,
                "deadband": self.sampler.deadband,
                "started": self.started,
                "version": FORMAT_VERSION,
            }
        )

    def _event(
        self, elapsed: float, kind: str, tag: str | None = None, **extra: Any
    ) -> None:
        """Write an event row; ``extra`` values that are None are omitted."""
        row = {**self._stamp(elapsed), "type": kind}
        if tag is not None:
            row["tag"] = tag
        row.update({k: v for k, v in extra.items() if v is not None})
        self._write(row)

    def _finalize(self, reason: str) -> None:
        with self._wlock:
            if self._finished:
                return
            self._finished = True
        elapsed = self.clock.now() - self._start
        self._write(
            {
                **self._stamp(elapsed),
                "type": "stopped",
                "reason": reason,
                "samples": self.samples,
                "rows": self.rows,
            }
        )
        with self._wlock:
            if self._file is not None:
                self._file.close()
                self._file = None
        self.stop_reason = reason
        assert self._wall_start is not None
        self.stopped = _iso(self._wall_start + timedelta(seconds=elapsed))
        if self.status != "error":
            self.status = "stopped"

    # -- sampling loop ---------------------------------------------------
    def start_thread(self) -> None:
        """Start the sampling loop on a daemon thread."""
        self._thread = threading.Thread(
            target=self.run, name=f"logger-{self.id}", daemon=True
        )
        self._thread.start()

    def run(self) -> None:
        """Run the sampling loop to completion (called on the logger's thread)."""
        reason = "requested"
        try:
            reason = self._loop()
        except Exception as exc:
            self.status = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            reason = "error"
        finally:
            self._finalize(reason)
            # Release this logger's controller connection right away.
            self.manager.close_all()

    def _loop(self) -> str:
        clock = self.clock
        start = self._start
        interval = self.interval
        k = 0
        down = False
        while True:
            now = clock.now()
            elapsed = now - start
            if elapsed >= self.max_duration_s:
                return "max_duration"
            delay = start + k * interval - now
            if delay > 1e-9:
                if clock.wait(self._stop, min(delay, self.max_duration_s - elapsed)):
                    return self._stop_reason or "requested"
                continue
            if self._stop.is_set():
                return self._stop_reason or "requested"
            try:
                results = self.sampler.cycle()
            except LogixTagError as exc:
                elapsed = clock.now() - start
                self.last_error = str(exc)
                if not down:
                    down = True
                    self.status = "reconnecting"
                    self._event(elapsed, "comm_error", error=str(exc))
                retry = max(interval, DOWN_RETRY_S)
                k = math.ceil((elapsed + retry) / interval - 1e-9)
                continue
            t = clock.now() - start
            if down:
                down = False
                self.status = "running"
                self._event(t, "comm_restored")
            events, changed, current = self.sampler.process(results)
            for kind, tag, err in events:
                self._event(t, kind, tag, error=err)
            values = current if self.mode == "every_sample" else changed
            if values:
                self._write({**self._stamp(t), "v": values})
                self.rows += 1
            self.samples += 1
            if self.first_sample_s is None:
                self.first_sample_s = t
            self.last_sample_s = t
            if self.max_samples is not None and self.samples >= self.max_samples:
                return "max_samples"
            now = clock.now()
            k += 1
            if start + k * interval < now - 1e-9:
                k = math.floor((now - start) / interval) + 1
                self.overruns += 1

    # -- control ---------------------------------------------------------
    def stop(self, reason: str = "requested") -> None:
        """Request a stop, wait up to 5 s for the thread, and finalize the log.

        Args:
            reason: Stop reason recorded in the log (first reason wins).
        """
        self._stop_reason = self._stop_reason or reason
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            if thread is not threading.current_thread():
                thread.join(5)
            return
        self._finalize(self._stop_reason)

    @property
    def active(self) -> bool:
        """Whether the logger is running or reconnecting."""
        return self.status in ("running", "reconnecting")

    def info(self) -> dict[str, Any]:
        """Return a status summary, omitting None fields."""
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "status": self.status,
            "tags": len(self.sampler.tags_map),
            "samples": self.samples,
            "rows": self.rows,
            "overruns": self.overruns,
            "started": self.started,
            "stopped": self.stopped,
            "stop_reason": self.stop_reason,
            "last_error": self.last_error,
            "file": str(self.path),
        }
        return {k: v for k, v in out.items() if v is not None}


class LoggerRegistry:
    """All loggers for this server process."""

    def __init__(
        self,
        config: Config,
        manager_factory: Callable[[], ConnectionManager] | None = None,
        clock: Clock | None = None,
        threaded: bool = True,
    ) -> None:
        """Create an empty registry.

        Args:
            config: Server settings (log directory).
            manager_factory: Builds a connection manager per logger; defaults to
                ``ConnectionManager(config)``.
            clock: Time source; defaults to the module clock.
            threaded: Whether started loggers run on their own thread.
        """
        self.config = config
        self._manager_factory = manager_factory or (lambda: ConnectionManager(config))
        self._clock = clock
        self._threaded = threaded
        self._lock = threading.Lock()
        self._loggers: dict[str, Logger] = {}
        self._counter = 0

    def start(
        self,
        tags: list[str],
        program: str | None,
        host: str | None,
        interval_ms: float,
        mode: str,
        deadband: float,
        name: str | None,
        max_duration_s: float,
        max_samples: int | None,
    ) -> dict[str, Any]:
        """Validate, prepare and start a new logger.

        Args:
            tags: Tag names to log.
            program: Program name used to resolve bare tag names.
            host: Controller address, or None for the configured default.
            interval_ms: Sampling interval in milliseconds (minimum enforced).
            mode: ``on_change`` or ``every_sample``.
            deadband: Minimum absolute change for numeric values.
            name: Optional label used in the file name.
            max_duration_s: Duration limit in seconds (clamped).
            max_samples: Sample limit, or None for no limit.

        Returns:
            Logger id, file path, resolved tags and effective settings.

        Raises:
            LogixTagError: On invalid arguments, too many running loggers, or if
                no tag can be sampled.
        """
        if mode not in ("on_change", "every_sample"):
            raise LogixTagError("`mode` must be 'on_change' or 'every_sample'.")
        interval_ms = max(float(interval_ms), MIN_INTERVAL_MS)
        max_duration_s = max(1.0, min(float(max_duration_s), HARD_MAX_DURATION_S))
        if max_samples is not None and max_samples < 1:
            raise LogixTagError("`max_samples` must be at least 1.")
        clock = self._clock or CLOCK
        with self._lock:
            running = sum(1 for lg in self._loggers.values() if lg.active)
            if running >= MAX_RUNNING_LOGGERS:
                raise LogixTagError(
                    f"{MAX_RUNNING_LOGGERS} loggers are already running; stop one "
                    "with stop_logger first."
                )
        manager = self._manager_factory()
        sampler = Sampler(manager, host, program, tags, deadband)
        try:
            sampler.prepare()
        except Exception:
            manager.close_all()
            raise
        with self._lock:
            if sum(1 for lg in self._loggers.values() if lg.active) >= (
                MAX_RUNNING_LOGGERS
            ):
                raise LogixTagError("Too many running loggers.")
            self._counter += 1
            logger_id = f"log{self._counter}"
            stamp = clock.wall().strftime("%Y%m%d-%H%M%S")
            label = _sanitize(name) if name else ""
            path = Path(self.config.log_dir) / f"{stamp}_{label or logger_id}.jsonl"
            if label and path.exists():
                path = path.with_name(f"{stamp}_{label}_{logger_id}.jsonl")
            logger = Logger(
                logger_id,
                name,
                manager,
                host,
                sampler,
                path,
                interval_ms,
                mode,
                max_duration_s,
                max_samples,
                clock,
            )
            logger.open()
            self._loggers[logger_id] = logger
        if self._threaded:
            logger.start_thread()
        result: dict[str, Any] = {
            "id": logger_id,
            "file": str(path),
            "tags": sampler.tags_map,
        }
        if sampler.rejected:
            result["rejected"] = sampler.rejected
        result.update(interval_ms=interval_ms, mode=mode, max_duration_s=max_duration_s)
        return result

    def get(self, logger_id: str) -> Logger:
        """Look up a logger by id.

        Args:
            logger_id: Identifier returned by ``start``.

        Returns:
            The logger.

        Raises:
            LogixTagError: If the id is unknown.
        """
        with self._lock:
            logger = self._loggers.get(logger_id)
            known = ", ".join(self._loggers) or "none"
        if logger is None:
            raise LogixTagError(
                f"Unknown logger {logger_id!r}. Known loggers: {known}."
            )
        return logger

    def list(self) -> list[dict[str, Any]]:
        """Return the info summary of every logger."""
        with self._lock:
            loggers = list(self._loggers.values())
        return [lg.info() for lg in loggers]

    def stop_all(self, reason: str = "shutdown") -> None:
        """Stop every unfinished logger and close all their connections.

        Args:
            reason: Stop reason recorded in the logs.
        """
        with self._lock:
            loggers = list(self._loggers.values())
        for lg in loggers:
            if not lg._finished:
                lg.stop(reason)
            lg.manager.close_all()


# -- reading logs back ---------------------------------------------------------


def read_log(path: Path) -> list[dict[str, Any]]:
    """Parse a JSONL log, skipping a partially written trailing line."""
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _header(lines: list[dict[str, Any]]) -> dict[str, Any]:
    for line in lines:
        if line.get("type") == "header":
            return line
    raise LogixTagError("Log file has no header.")


def _check_tags(header: dict[str, Any], tags: list[str] | None) -> list[str] | None:
    if tags is None:
        return None
    unknown = [t for t in tags if t not in header["tags"]]
    if unknown:
        raise LogixTagError(
            f"Tags not in this logger: {unknown}. Logged tags: {list(header['tags'])}."
        )
    return list(tags)


def logger_data(
    logger: Logger,
    since_s: float | None,
    until_s: float | None,
    tags: list[str] | None,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    """Return a page of raw log rows.

    Args:
        logger: Logger whose file is read.
        since_s: Keep rows at or after this elapsed time, if given.
        until_s: Keep rows at or before this elapsed time, if given.
        tags: Restrict to these logged tags, if given.
        limit: Page size (clamped to 1-1000).
        offset: Rows to skip (minimum 0).

    Returns:
        Header, total matching rows, paging info and the page of rows.

    Raises:
        LogixTagError: If the log has no header or a tag was not logged.
    """
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    lines = read_log(logger.path)
    header = _header(lines)
    wanted = _check_tags(header, tags)
    rows: list[dict[str, Any]] = []
    for line in lines:
        kind = line.get("type")
        if kind in ("header", "stopped"):
            continue
        s = line.get("s", 0)
        if (since_s is not None and s < since_s) or (
            until_s is not None and s > until_s
        ):
            continue
        if wanted is not None:
            if "v" in line:
                kept = {k: v for k, v in line["v"].items() if k in wanted}
                if not kept:
                    continue
                line = {**line, "v": kept}
            elif line.get("tag") is not None and line["tag"] not in wanted:
                continue
        rows.append(line)
    result: dict[str, Any] = {
        "id": logger.id,
        "header": header,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
    }
    if offset + limit < len(rows):
        result["next_offset"] = offset + limit
    result["rows"] = rows[offset : offset + limit]
    return result


def logger_summary(logger: Logger, tags: list[str] | None) -> dict[str, Any]:
    """Summarize a log per tag, plus sample counts and communication outages.

    Args:
        logger: Logger whose file is read.
        tags: Restrict to these logged tags; None means all.

    Returns:
        The summary dict.

    Raises:
        LogixTagError: If the log has no header or a tag was not logged.
    """
    lines = read_log(logger.path)
    header = _header(lines)
    wanted = _check_tags(header, tags) or list(header["tags"])
    end_s = 0.0
    footer: dict[str, Any] | None = None
    series: dict[str, list[tuple[float, Any]]] = {t: [] for t in wanted}
    errors = dict.fromkeys(wanted, 0)
    outages: list[dict[str, Any]] = []
    for line in lines:
        end_s = max(end_s, line.get("s", 0) or 0)
        kind = line.get("type")
        if kind == "stopped":
            footer = line
        elif kind == "comm_error":
            outages.append({"start_s": line["s"], "end_s": None})
        elif kind == "comm_restored" and outages and outages[-1]["end_s"] is None:
            outages[-1]["end_s"] = line["s"]
        elif kind == "tag_error" and line.get("tag") in errors:
            errors[line["tag"]] += 1
        elif "v" in line:
            for tag, value in line["v"].items():
                if tag in series:
                    series[tag].append((line["s"], value))
    samples = footer["samples"] if footer else logger.samples
    rows = footer["rows"] if footer else logger.rows
    sample_interval = None
    if samples > 1 and logger.first_sample_s is not None:
        span = (logger.last_sample_s or 0) - logger.first_sample_s
        sample_interval = _s(span / (samples - 1) * 1000)
    summary: dict[str, Any] = {
        "id": logger.id,
        "samples": samples,
        "rows": rows,
        "duration_s": _s(end_s),
        "interval_ms_actual": sample_interval,
        "overruns": logger.overruns,
        "comm_outages": outages,
        "status": logger.status,
        "mean_method": "time_weighted",
    }
    summary["tags"] = {
        tag: _tag_summary(series[tag], end_s) | ({"errors": errors[tag]})
        for tag in wanted
    }
    return summary


def _holds(
    points: list[tuple[float, Any]], end_s: float
) -> Iterator[tuple[Any, float]]:
    """Yield (value, seconds held) until the next logged value or the log end."""
    for i, (s, value) in enumerate(points):
        nxt = points[i + 1][0] if i + 1 < len(points) else end_s
        yield value, max(0.0, nxt - s)


def _tag_summary(points: list[tuple[float, Any]], end_s: float) -> dict[str, Any]:
    if not points:
        return {"type": "none", "samples": 0}
    values = [v for _, v in points]
    first, last = values[0], values[-1]
    change_s = [
        points[i][0] for i in range(1, len(points)) if values[i] != values[i - 1]
    ]
    if isinstance(first, bool):
        t_true = sum(d for v, d in _holds(points, end_s) if v is True)
        t_false = sum(d for v, d in _holds(points, end_s) if v is False)
        rising = sum(
            1
            for i in range(1, len(values))
            if values[i - 1] is False and values[i] is True
        )
        falling = sum(
            1
            for i in range(1, len(values))
            if values[i - 1] is True and values[i] is False
        )
        return {
            "type": "bool",
            "first": first,
            "last": last,
            "rising": rising,
            "falling": falling,
            "time_true_s": _s(t_true),
            "time_false_s": _s(t_false),
            "last_change_s": change_s[-1] if change_s else None,
        }
    if _is_num(first):
        nums = [(s, v) for s, v in points if _is_num(v)]
        weighted = list(_holds(nums, end_s))
        total = sum(d for _, d in weighted)
        if total > 0:
            mean = sum(v * d for v, d in weighted) / total
        else:
            mean = sum(v for _, v in nums) / len(nums)
        return {
            "type": "numeric",
            "first": first,
            "last": last,
            "min": min(v for _, v in nums),
            "max": max(v for _, v in nums),
            "mean": round(mean, 6),
            "changes": len(change_s),
        }
    distinct: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = json.dumps(value, sort_keys=True)
        if key not in seen:
            seen.add(key)
            if len(distinct) < MAX_DISTINCT:
                distinct.append(value)
    out: dict[str, Any] = {
        "type": "other",
        "first": first,
        "last": last,
        "changes": len(change_s),
        "distinct": distinct,
    }
    if len(seen) > MAX_DISTINCT:
        out["distinct_capped"] = True
    return out


def _csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, dict | list):
        return json.dumps(value, separators=(",", ":"))
    return value


def export_csv(logger: Logger) -> dict[str, Any]:
    """Write the log as a CSV next to the JSONL file, carrying values forward.

    Args:
        logger: Logger whose file is read.

    Returns:
        The CSV path, row count and column names.

    Raises:
        LogixTagError: If the log has no header.
    """
    lines = read_log(logger.path)
    header = _header(lines)
    tags = list(header["tags"])
    out_path = logger.path.with_suffix(".csv")
    current: dict[str, Any] = {}
    count = 0
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time", "s", *tags])
        for line in lines:
            if "v" not in line:
                continue
            current.update(line["v"])
            writer.writerow(
                [line["t"], line["s"], *(_csv_cell(current.get(t)) for t in tags)]
            )
            count += 1
    return {"file": str(out_path), "rows": count, "columns": ["time", "s", *tags]}
