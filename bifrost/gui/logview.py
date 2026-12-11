"""Turn command output blocks into uniform lines the log view can draw and scroll."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from bifrost.gui.blocks import Block, Section, Status, Table, Text

Measure = Callable[[str], int]  # pixel width of a string in the log font
CELL_MAX_CHARS = 48
CELL_PAD = 18
_NUMERIC = re.compile(r"^[-+]?[\d.,]+%?$")


INLINE_ROWS = 30  # longer tables show this many rows in the log and open in the table browser
MIN_PREFIX = 12
EMPTY_VALUES = ("", "—", "-")  # fields with nothing to say are left out
RECORD_MAX_ROWS = 8  # a short table with several columns reads better as one card per row
FIELD_GAP = 36  # pixels between the fields of a record line
STATUS_INDENT = 36  # pixels the status icon takes before the text


def common_prefix(values: Iterable[str]) -> str:
    """Directory prefix shared by path-like values, or "" when there is nothing to factor out.

    Used to drop the part of long paths that is identical on every row, so that what is
    left is what tells the rows apart.
    """
    items = [v for v in values if v]
    if len(items) < 2 or sum(v.startswith("/") for v in items) < len(items) * 0.9:
        return ""
    paths = [v for v in items if v.startswith("/")]
    first, last = min(paths), max(paths)  # the extremes bound every common prefix
    size = 0
    while size < len(first) and size < len(last) and first[size] == last[size]:
        size += 1
    prefix = first[:size]
    cut = prefix.rfind("/") + 1
    return prefix[:cut] if cut >= MIN_PREFIX else ""


@dataclass(frozen=True)
class VLine:
    kind: Literal[
        "text",
        "note",
        "gap",
        "title",
        "head",
        "row",
        "section",
        "ok",
        "warn",
        "error",
        "record",
        "fields",
    ]
    text: str = ""
    cells: tuple[str, ...] = ()
    widths: tuple[int, ...] = ()  # pixel width of each column
    right: tuple[bool, ...] = ()  # right-align the column (numbers)
    alt: bool = False  # shaded row
    indent: bool = False  # under a status line: start after its icon
    tone: str = ""  # "ok" | "warn" | "error" colour of a record's dot
    tones: tuple[str, ...] = ()  # per cell of a "fields" line, like tone


def wrap(measure: Measure, text: str, width: int) -> list[str]:
    """Split text into pieces that fit width, preferring to break at spaces."""
    lines: list[str] = []
    while text and measure(text) > width:
        low, high = 1, len(text)
        while low < high:  # largest prefix that fits
            mid = (low + high + 1) // 2
            if measure(text[:mid]) <= width:
                low = mid
            else:
                high = mid - 1
        cut = text.rfind(" ", 0, low + 1)
        cut = cut if cut > low // 2 else low
        lines.append(text[:cut].rstrip())
        text = text[cut:].lstrip(" ")
    lines.append(text)
    return lines


def shorten(text: str, limit: int = CELL_MAX_CHARS) -> str:
    """Keep the start and the end of a long value, e.g. a path, and elide the middle."""
    if len(text) <= limit:
        return text
    head = (limit - 1) // 2
    return text[:head] + "…" + text[-(limit - 1 - head) :]


_TONES = {
    "ok": "ok fresh active running loaded enabled yes done synced connected up",
    "warn": "stale inactive dead skipped disabled no",
    "error": "failed error expired stale-error unreachable down",
}
_WORD_TONE = {word: tone for tone, words in _TONES.items() for word in words.split()}
_RANK = {"": 0, "ok": 1, "warn": 2, "error": 3}
_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?$")


def value_tone(value: str) -> str:
    """Colour of a state word such as "fresh" or "active/waiting"; "" for anything else."""
    tones = [_WORD_TONE.get(part, "") for part in value.strip().lower().split("/")]
    return max(tones, key=_RANK.__getitem__)


def tidy(value: str) -> str:
    """A timestamp as "date time" without seconds and zone; any other value unchanged."""
    match = _ISO.match(value)
    return f"{match.group(1)} {match.group(2)}" if match else value


def large_table(table: Table) -> bool:
    return len(table.rows) > INLINE_ROWS


def _as_records(table: Table) -> bool:
    """Short tables with several columns, unless they hold paths (which are better aligned)."""
    if len(table.columns) < 3 or not 0 < len(table.rows) <= RECORD_MAX_ROWS:
        return False
    return not any(
        common_prefix(row[i] for row in table.rows if i < len(row))
        for i in range(len(table.columns))
    )


def _record_lines(measure: Measure, table: Table, width: int) -> list[VLine]:
    """One card per row: its first cell as the title, the other columns as labelled fields."""
    lines = [VLine("gap")]
    if table.title:
        lines.append(VLine("title", text=table.title))
    for row in table.rows:
        cells = [tidy(c) for c in row[: len(table.columns)]]
        cells += [""] * (len(table.columns) - len(cells))
        tones = [value_tone(c) for c in cells[1:]]
        worst = max(tones, key=_RANK.__getitem__, default="")
        lines.append(VLine("gap"))
        lines.append(VLine("record", text=shorten(cells[0], 60), tone=worst))
        line: list[tuple[str, str, str]] = []
        used = 0
        for label, value, tone in zip(table.columns[1:], cells[1:], tones, strict=True):
            if value in EMPTY_VALUES:
                continue
            size = measure(f"{label} {value}")
            if line and used + FIELD_GAP + size > width - STATUS_INDENT:
                lines.append(_fields_line(line))
                line, used = [], 0
            used += size + (FIELD_GAP if line else 0)
            line.append((label, value, tone))
        if line:
            lines.append(_fields_line(line))
    lines.append(VLine("gap"))
    return lines


def _fields_line(fields: list[tuple[str, str, str]]) -> VLine:
    cells = tuple(c for label, value, _ in fields for c in (label, value))
    tones = tuple(t for _, _, tone in fields for t in ("", tone))
    return VLine("fields", cells=cells, tones=tones)


def _table_lines(measure: Measure, table: Table) -> tuple[list[VLine], int]:
    shown = table.rows[:INLINE_ROWS]
    columns = len(table.columns)
    prefixes = [common_prefix(row[i] for row in table.rows if i < len(row)) for i in range(columns)]
    cells = [
        [
            shorten(c[len(prefixes[i]) :] if prefixes[i] and c.startswith(prefixes[i]) else c)
            for i, c in enumerate(row[:columns])
        ]
        for row in shown
    ]
    widths = tuple(
        max([measure(table.columns[i])] + [measure(row[i]) for row in cells if i < len(row)])
        + CELL_PAD
        for i in range(columns)
    )
    right = tuple(
        bool(cells) and all(i < len(r) and bool(_NUMERIC.match(r[i])) for r in cells)
        for i in range(columns)
    )
    lines = [VLine("gap")]
    if table.title:
        suffix = f" ({len(table.rows)} rows)" if large_table(table) else ""
        lines.append(VLine("title", text=table.title + suffix))
    for name, prefix in zip(table.columns, prefixes, strict=True):
        if prefix:
            lines.append(VLine("note", text=f"{name}: {prefix}..."))
    lines.append(VLine("head", cells=tuple(table.columns), widths=widths, right=right))
    for index, row in enumerate(cells):
        padded = tuple(row) + ("",) * (columns - len(row))
        shaded = index % 2 == 1
        lines.append(VLine("row", cells=padded[:columns], widths=widths, right=right, alt=shaded))
    if large_table(table):
        hidden = len(table.rows) - INLINE_ROWS
        lines.append(VLine("note", text=f"... {hidden} more rows. Press A to browse all of them."))
    lines.append(VLine("gap"))
    return lines, sum(widths)


def layout_blocks(blocks: Iterable[Block], measure: Measure, width: int) -> tuple[list[VLine], int]:
    """Lines for blocks, plus the pixel width of the widest table (for panning)."""
    lines: list[VLine] = []
    widest = 0
    for block in blocks:
        if isinstance(block, Text):
            for row in block.text.split("\n"):  # a newline is not a glyph the font can draw
                lines.extend(VLine("text", text=part) for part in wrap(measure, row, width))
        elif isinstance(block, Section):
            lines.extend([VLine("gap"), VLine("section", text=block.title)])
        elif isinstance(block, Status):
            room = width - STATUS_INDENT
            first, *more = wrap(measure, block.text, room) or [""]
            lines.append(VLine(block.level, text=first))  # type: ignore[arg-type]
            lines.extend(VLine("text", text=part, indent=True) for part in more)
            if block.detail:
                lines.extend(
                    VLine("note", text=part, indent=True)
                    for part in wrap(measure, block.detail, room)
                )
        elif isinstance(block, Table):
            if _as_records(block):
                lines.extend(_record_lines(measure, block, width))
                continue
            table_lines, table_width = _table_lines(measure, block)
            lines.extend(table_lines)
            widest = max(widest, table_width)
    return lines, widest
