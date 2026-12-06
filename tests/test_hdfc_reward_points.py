"""HDFC per-row reward points.

The newer HDFC layout ("07/11/2026| 01:20") prints a row's reward value on
its own line with a sign: "+ 65" on a purchase, "- 85" on a reversal. A row
with no reward line has no sign. A number inside the merchant name
("A 39 NOBLE") is part of the narration, not a reward value. The older layout
("15/06/2025 13:45:00") prints the reward value without a sign.

These fixtures are fabricated word boxes: merchants and amounts are invented.
"""

from typing import Any

from cc_parser.parsers.hdfc import HdfcParser


def _row(doctop: float, cells: list[str]) -> list[dict[str, Any]]:
    """Build word boxes for one visual line, left to right."""
    words = []
    x = 100.0
    for text in cells:
        words.append(
            {"text": text, "x0": x, "x1": x + 6.0 * len(text), "doctop": doctop}
        )
        x += 6.0 * len(text) + 8.0
    return words


def _rows_by_narration(rows: list[list[dict[str, Any]]]) -> dict[str, list[Any]]:
    """Parse the rows as one HDFC page and index every transaction by narration."""
    words = [word for row in rows for word in row]
    raw = {
        "file": "statement.pdf",
        "pages": [{"page_number": 1, "words": words, "text": ""}],
    }
    parsed = HdfcParser().parse(raw)
    indexed: dict[str, list[Any]] = {}
    for txn in [*parsed.transactions, *parsed.payments_refunds]:
        indexed.setdefault(txn.narration, []).append(txn)
    return indexed


def test_number_in_merchant_name_stays_in_narration() -> None:
    """A row with no reward line keeps the whole merchant name."""
    rows = _rows_by_narration(
        [
            _row(
                100.0,
                [
                    "07/11/2026|",
                    "01:20",
                    "A",
                    "39",
                    "NOBLE",
                    "PLUSMUMBAI",
                    "C",
                    "120.00",
                    "l",
                ],
            ),
        ]
    )

    [txn] = rows["A 39 NOBLE PLUSMUMBAI"]
    assert txn.amount == "120.00"
    assert txn.reward_points is None


def test_signed_reward_line_is_read_as_reward_points() -> None:
    """A "+" or "-" reward line still gives the row's reward points."""
    rows = _rows_by_narration(
        [
            _row(
                100.0,
                [
                    "07/11/2026|",
                    "20:57",
                    "A",
                    "39",
                    "NOBLE",
                    "PLUSMUMBAI",
                    "+",
                    "65",
                    "C",
                    "1,500.00",
                    "l",
                ],
            ),
            _row(
                120.0,
                [
                    "08/11/2026|",
                    "11:05",
                    "QUILL",
                    "BOOKS",
                    "-",
                    "85",
                    "C",
                    "900.00",
                    "l",
                ],
            ),
        ]
    )

    [purchase] = rows["A 39 NOBLE PLUSMUMBAI"]
    assert purchase.reward_points == "65"
    [reversal] = rows["QUILL BOOKS"]
    assert reversal.reward_points == "85"


def test_unsigned_layout_reads_bare_reward_value() -> None:
    """The older layout prints an unsigned reward value after the merchant."""
    rows = _rows_by_narration(
        [
            _row(
                100.0,
                ["15/06/2025", "13:45:00", "QUILL", "CAFE", "PUNE", "21", "450.00"],
            ),
        ]
    )

    [txn] = rows["QUILL CAFE PUNE"]
    assert txn.reward_points == "21"
