"""Shared scanner for top-level Markdown H2 sections."""

from __future__ import annotations

import re
from collections.abc import Iterator


_HEADING = re.compile(r"^## ([^#].*?)\s*$")
_DEVFLOW_BLOCK_BEGIN = re.compile(r"^<!--\s*DEVFLOW_[A-Z0-9_]+_BEGIN\s*-->\s*$")


def iter_h2_sections(
    body: str,
    *,
    reset_on_devflow_blocks: bool = False,
) -> Iterator[tuple[str, str]]:
    """Yield H2 names and raw bodies while preserving caller-specific policy."""
    yield from iter_heading_sections(body, level=2, reset_on_devflow_blocks=reset_on_devflow_blocks)


def iter_heading_sections(body: str, *, level: int, reset_on_devflow_blocks: bool = False):
    """Reuse the same scanner for an exact nested section within its parent."""
    if type(level) is not int or not 1 <= level <= 6:
        raise ValueError("invalid Markdown heading level")
    heading = _HEADING if level == 2 else re.compile(r"^" + "#" * level + r" ([^#].*?)\s*$")
    body = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    current: str | None = None
    lines: list[str] = []

    for line in body.split("\n"):
        if reset_on_devflow_blocks and _DEVFLOW_BLOCK_BEGIN.match(line):
            if current is not None:
                yield current, "\n".join(lines)
            current = None
            lines = []
            continue
        match = heading.match(line)
        if match:
            if current is not None:
                yield current, "\n".join(lines)
            current = match.group(1).strip()
            lines = []
            continue
        if current is not None:
            lines.append(line)

    if current is not None:
        yield current, "\n".join(lines)
