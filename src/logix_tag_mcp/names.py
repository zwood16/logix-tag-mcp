"""Tag name resolution between l5x-mcp style bare names and online full names."""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Mapping
from typing import Any

PROGRAM_PREFIX = "Program:"


def split_base(name: str) -> tuple[str, str]:
    """Split ``name`` into (base tag name, member/index/element suffix).

    The base ends at the first ``.``, ``[`` or ``{``. For an already-qualified
    ``Program:X.tag...`` name the base is ``Program:X.tag``. Module names contain
    colons (``Local:1:I.Pt00.Data`` -> base ``Local:1:I``).
    """
    start = 0
    if name.lower().startswith(PROGRAM_PREFIX.lower()):
        dot = name.find(".")
        if dot == -1:
            return name, ""
        start = dot + 1
    for i in range(start, len(name)):
        if name[i] in ".[{":
            return name[:i], name[i:]
    return name, ""


def _lower_index(tags: Iterable[str]) -> dict[str, str]:
    return {t.lower(): t for t in tags}


def resolve(name: str, program: str | None, tags: Mapping[str, Any]) -> str:
    """Resolve ``name`` to the full name usable online.

    Order: already ``Program:`` qualified (casing of the base normalized if known),
    then ``Program:{program}.{base}`` if it exists, then a controller-scope tag.
    Unknown names are returned unchanged so the read reports not-found.
    """
    name = name.strip()
    base, suffix = split_base(name)
    index = _lower_index(tags)
    if base.lower().startswith(PROGRAM_PREFIX.lower()):
        return index.get(base.lower(), base) + suffix
    if program:
        prog_name = _real_program(program, tags)
        if prog_name is not None:
            full = index.get(f"{PROGRAM_PREFIX}{prog_name}.{base}".lower())
            if full is not None:
                return full + suffix
    real = index.get(base.lower())
    if real is not None:
        return real + suffix
    return name


def _real_program(program: str, tags: Mapping[str, Any]) -> str | None:
    """Real-cased program name from tag keys, or None if the program is unknown."""
    wanted = program.strip()
    if wanted.lower().startswith(PROGRAM_PREFIX.lower()):
        wanted = wanted[len(PROGRAM_PREFIX) :]
    wanted = wanted.lower()
    for key in tags:
        if key.startswith(PROGRAM_PREFIX):
            prog = key[len(PROGRAM_PREFIX) :].split(".", 1)[0]
            if prog.lower() == wanted:
                return prog
    return None


def bare_name(full: str) -> str:
    """Tag name without any ``Program:X.`` prefix."""
    if full.startswith(PROGRAM_PREFIX):
        return full.split(".", 1)[1] if "." in full else full
    return full


def program_of(full: str) -> str | None:
    """Program name for a program-scoped tag, else None."""
    if full.startswith(PROGRAM_PREFIX):
        return full[len(PROGRAM_PREFIX) :].split(".", 1)[0]
    return None


def suggest(name: str, tags: Iterable[str], n: int = 5) -> list[str]:
    """Close matches for ``name`` against bare and full tag names.

    Returns full tag names.
    """
    base, _ = split_base(name.strip())
    base = bare_name(base) if base.startswith(PROGRAM_PREFIX) else base
    lookup: dict[str, list[str]] = {}
    for full in tags:
        lookup.setdefault(full.lower(), []).append(full)
        lookup.setdefault(bare_name(full).lower(), []).append(full)
    out: list[str] = []
    for key in difflib.get_close_matches(
        base.lower(), list(lookup), n=n * 2, cutoff=0.6
    ):
        for full in lookup[key]:
            if full not in out:
                out.append(full)
    return out[:n]
