"""Minimal HCL editing — enough to rewrite one attribute in one block.

Not a parser. A parser would let us reformat, and reformatting someone's
Terraform to fix a one-token cost issue is how a tool gets reverted. This finds
the block, finds the attribute, and changes the value, leaving every other byte
of the file exactly as it was.

Brace matching skips over strings and comments, because a `{` inside a tag value
or a `#` comment is not a block boundary and treating it as one would corrupt
the file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Edit:
    line: int          # 1-indexed line that changed
    before: str
    after: str


def block_extent(lines: list[str], start_line: int) -> tuple[int, int] | None:
    """Half-open [start, end) line range of the block opening at `start_line`.

    `start_line` is 1-indexed and must be the `resource "..." "..." {` line.
    """
    index = start_line - 1
    if index < 0 or index >= len(lines):
        return None

    depth = 0
    seen_open = False
    for offset in range(index, len(lines)):
        depth += _net_braces(lines[offset])
        if depth > 0:
            seen_open = True
        if seen_open and depth <= 0:
            return index, offset + 1
    return None


def _net_braces(line: str) -> int:
    """Braces in a line, ignoring those inside strings or comments."""
    depth = 0
    in_string = False
    escaped = False

    iterator = enumerate(line)
    for position, char in iterator:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "#":
            break
        if char == "/" and line[position : position + 2] == "//":
            break
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
    return depth


def set_attribute(
    source: str, block_line: int, attribute: str, value: str, *, expect: str | None = None
) -> tuple[str, Edit] | None:
    """Rewrite `attribute = ...` inside the block opening at `block_line`.

    Returns None when the block or attribute is not found, or when `expect` is
    given and the current value does not match — because acting on a resource
    that has already changed underneath us is exactly how an automated edit
    breaks something.
    """
    lines = source.splitlines(keepends=True)
    extent = block_extent(lines, block_line)
    if extent is None:
        return None

    start, end = extent
    pattern = re.compile(
        rf'^(?P<indent>\s*){re.escape(attribute)}(?P<gap>\s*=\s*)(?P<value>.+?)(?P<trail>\s*(?:#.*)?)$'
    )

    for offset in range(start, end):
        # Only top-level attributes of this block: a nested block's attribute
        # of the same name is a different thing.
        if _depth_at(lines, start, offset) != 1:
            continue
        match = pattern.match(lines[offset].rstrip("\n"))
        if not match:
            continue

        current = match.group("value").strip()
        if expect is not None and current.strip('"') != expect:
            return None

        newline = "\n" if lines[offset].endswith("\n") else ""
        replaced = (
            f'{match.group("indent")}{attribute}{match.group("gap")}'
            f'"{value}"{match.group("trail")}{newline}'
        )
        edited = lines[:offset] + [replaced] + lines[offset + 1 :]
        return "".join(edited), Edit(
            line=offset + 1,
            before=lines[offset].rstrip("\n"),
            after=replaced.rstrip("\n"),
        )
    return None


def _depth_at(lines: list[str], start: int, target: int) -> int:
    """Brace depth at the *start* of `target`, relative to the block."""
    depth = 0
    for offset in range(start, target):
        depth += _net_braces(lines[offset])
    return depth


_TAGS_OPEN = re.compile(r'^(?P<indent>\s*)tags(?P<gap>\s*=\s*)\{\s*$')


def set_tag(
    source: str, block_line: int, key: str, value: str
) -> tuple[str, Edit] | None:
    """Add a tag to the block opening at `block_line`.

    Merges into an existing `tags = { ... }` when there is one, and creates the
    block otherwise. Returns None if the tag is already set to this value, so a
    correct resource produces no diff and no review noise.
    """
    lines = source.splitlines(keepends=True)
    extent = block_extent(lines, block_line)
    if extent is None:
        return None
    start, end = extent

    existing = re.compile(rf'^\s*{re.escape(key)}\s*=\s*"(?P<value>[^"]*)"')
    for offset in range(start, end):
        match = existing.match(lines[offset])
        if match:
            if match.group("value") == value:
                return None
            return set_attribute(source, block_line, key, value)

    for offset in range(start, end):
        opener = _TAGS_OPEN.match(lines[offset].rstrip("\n"))
        if not opener or _depth_at(lines, start, offset) != 1:
            continue
        indent = opener.group("indent") + "  "
        inserted = f'{indent}{key} = "{value}"\n'
        edited = lines[: offset + 1] + [inserted] + lines[offset + 1 :]
        return "".join(edited), Edit(
            line=offset + 2, before="", after=inserted.rstrip("\n")
        )

    # No tags block: create one just before the closing brace.
    closing = end - 1
    indent = _leading(lines[start]) + "  "
    block = [
        f"\n",
        f"{indent}tags = {{\n",
        f"{indent}  {key} = \"{value}\"\n",
        f"{indent}}}\n",
    ]
    edited = lines[:closing] + block + lines[closing:]
    return "".join(edited), Edit(
        line=closing + 2, before="", after=f'{indent}tags = {{'
    )


def _leading(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def append_block(source: str, block: str) -> tuple[str, Edit]:
    """Add a new top-level block at the end of the file."""
    trimmed = source.rstrip("\n")
    appended = f"{trimmed}\n\n{block.rstrip()}\n"
    return appended, Edit(
        line=len(trimmed.splitlines()) + 2,
        before="",
        after=block.strip().splitlines()[0],
    )
