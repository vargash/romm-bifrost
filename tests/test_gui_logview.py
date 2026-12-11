from __future__ import annotations

from bifrost.gui.blocks import Table, Text
from bifrost.gui.logview import layout_blocks, shorten, wrap


def measure(text: str) -> int:
    return 10 * len(text)  # fixed-width font, 10px per character


def test_wrap_breaks_at_spaces_and_splits_long_words() -> None:
    assert wrap(measure, "alpha beta gamma", 100) == ["alpha beta", "gamma"]
    assert wrap(measure, "x" * 25, 100) == ["x" * 10, "x" * 10, "x" * 5]
    assert wrap(measure, "short", 100) == ["short"]


def test_shorten_keeps_both_ends_of_a_long_value() -> None:
    long = "/home/u/Emulation/tools/downloaded_media/fbneo/backcovers/" + "a" * 30 + ".png"

    cut = shorten(long, 20)

    assert len(cut) == 20 and "…" in cut
    assert cut.startswith("/home/u") and cut.endswith(".png")
    assert shorten("small") == "small"


def test_table_becomes_aligned_lines_with_numbers_on_the_right() -> None:
    table = Table("Summary", ["Metric", "Value"], [["ROM symlinks", "2040"], ["Errors", "0"]])

    lines, widest = layout_blocks([Text("before"), table], measure, 500)

    kinds = [line.kind for line in lines]
    assert kinds == ["text", "gap", "title", "head", "row", "row", "gap"]
    head = lines[3]
    assert head.cells == ("Metric", "Value")
    assert head.right == (False, True)
    assert head.widths == lines[4].widths == lines[5].widths
    assert widest == sum(head.widths)
    assert lines[5].alt and not lines[4].alt


def test_ragged_rows_are_padded_and_long_cells_shortened() -> None:
    table = Table(None, ["a", "b"], [["x" * 100], ["1", "2", "extra"]])

    lines, _ = layout_blocks([table], measure, 500)

    rows = [line for line in lines if line.kind == "row"]
    assert len(rows[0].cells) == 2 and rows[0].cells[1] == ""
    assert len(rows[0].cells[0]) <= 48
    assert rows[1].cells == ("1", "2")


def test_status_lines_carry_their_level_and_indent_detail() -> None:
    from bifrost.gui.blocks import Section, parse_line

    assert parse_line('{"type": "section", "title": "Users"}') == Section("Users")
    assert parse_line('{"type": "status", "level": "bogus", "text": "x"}') == Text(
        '{"type": "status", "level": "bogus", "text": "x"}'
    )
    block = parse_line('{"type": "status", "level": "error", "text": "Mount", "detail": "gone"}')

    lines, _ = layout_blocks([Section("Users"), block], measure, 500)

    assert [(ln.kind, ln.text, ln.indent) for ln in lines] == [
        ("gap", "", False),
        ("section", "Users", False),
        ("error", "Mount", False),
        ("note", "gone", True),
    ]


def test_newlines_in_text_start_new_lines() -> None:
    lines, _ = layout_blocks([Text("\nTitle\nbody")], measure, 500)

    assert [ln.text for ln in lines] == ["", "Title", "body"]


def test_short_multi_column_table_becomes_one_record_per_row() -> None:
    table = Table(
        "Cache",
        ["Key", "Fetched at", "Age", "Status"],
        [
            ["roms", "2026-12-11T09:24:53+00:00", "3h 27m", "fresh"],
            ["firmware", "", "1d", "failed"],
        ],
    )

    lines, _ = layout_blocks([table], measure, 800)

    records = [ln for ln in lines if ln.kind == "record"]
    assert [(ln.text, ln.tone) for ln in records] == [("roms", "ok"), ("firmware", "error")]
    fields = [ln for ln in lines if ln.kind == "fields"]
    assert fields[0].cells == ("Fetched at", "2026-12-11 09:24", "Age", "3h 27m", "Status", "fresh")
    assert fields[0].tones == ("", "", "", "", "", "ok")
    assert fields[1].cells == ("Age", "1d", "Status", "failed")  # empty values are left out


def test_record_fields_wrap_to_the_width() -> None:
    table = Table(
        None, ["Unit", "Loaded", "Active"], [["bifrost-sync.timer", "loaded", "active/waiting"]]
    )

    lines, _ = layout_blocks([table], measure, 300)

    assert [ln.cells for ln in lines if ln.kind == "fields"] == [
        ("Loaded", "loaded"),
        ("Active", "active/waiting"),
    ]


def test_two_column_and_long_tables_stay_tables() -> None:
    pairs = Table("Status", ["Check", "Value"], [["ROMs", "10"], ["Saves", "3"]])
    long = Table("Many", ["A", "B", "C"], [["x", "y", "z"]] * 9)

    lines, _ = layout_blocks([pairs, long], measure, 800)

    assert not any(ln.kind in ("record", "fields") for ln in lines)


def test_value_tone_reads_state_words() -> None:
    from bifrost.gui.logview import value_tone

    assert value_tone("Fresh") == "ok"
    assert value_tone("active/waiting") == "ok"
    assert value_tone("inactive/dead") == "warn"
    assert value_tone("failed") == "error"
    assert value_tone("2040") == ""
