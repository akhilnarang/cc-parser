"""IDFC rows keep their own wrapped details and their foreign amount."""

from typing import Any

from cc_parser.parsers.idfc import IdfcParser


def _line(top: float, *cells: tuple[float, str]) -> list[dict[str, Any]]:
    """Build the extractor words of one visual line.

    Args:
        top: The y position of the line.
        cells: The x position and the text of each cell.

    Returns:
        The words, 8 points apart inside a cell.
    """
    return [
        {"text": word, "x0": x0 + offset * 8, "doctop": top}
        for x0, text in cells
        for offset, word in enumerate(text.split())
    ]


def _date(day: str) -> list[tuple[float, str]]:
    """Return the three date cells of a row in February 2026."""
    return [(35, day), (46, "Feb"), (62, "26")]


def test_a_wrapped_row_keeps_its_own_details_and_foreign_amount() -> None:
    """Rows in the IDFC table with its column positions and line spacing.

    A wrapped details cell is centred on the date line. The foreign amount
    stays in the narration, with or without a "Convert" button, and the
    counterparty is the merchant alone.
    """
    words = [
        *_line(192.1, (34, "Transaction"), (151, "Transaction Details"), (323, "EMI")),
        *_line(200.1, (34, "Date"), (323, "Eligibility"), (390, "Transactions")),
        *_line(216.5, (35, "Card Number:"), (90, "XXXX"), (114, "0000")),
        *_line(230.7, (35, "Purchases, EMIs & Other Debits")),
        *_line(248.8, (152, "SAMPLE TRAVEL PVT LT -")),
        *_line(
            258.2,
            *_date("01"),
            (152, "Interest Amount Amortization -"),
            (512, "1,100.00"),
            (547, "DR"),
        ),
        *_line(266.8, (152, "<1/3>")),
        *_line(285.0, *_date("01"), (152, "SGST"), (523, "99.00"), (547, "DR")),
        *_line(299.9, (152, "SAMPLE MART-GATE T9 EAST,")),
        *_line(
            304.7,
            *_date("02"),
            (393, "SGD"),
            (421, "8.00"),
            (519, "560.00"),
            (547, "DR"),
        ),
        *_line(308.9, (152, "Sampletown")),
        *_line(
            324.3,
            *_date("02"),
            (152, "SAMPLE MART PLAZA, Sampletown"),
            (325, "Convert"),
            (393, "SGD"),
            (421, "31.00"),
            (512, "2,170.00"),
            (547, "DR"),
        ),
        *_line(339.3, (152, "SAMPLE ROAST RIVER S,")),
        *_line(
            344.0,
            *_date("03"),
            (325, "Convert"),
            (393, "THB"),
            (421, "1500.00"),
            (512, "4,200.00"),
            (547, "DR"),
        ),
        *_line(348.3, (152, "SAMPLEVILLE")),
        *_line(364.5, (152, "WWW.SAMPLE.COM*SAMPLE RIDE(AB,")),
        *_line(
            369.2,
            *_date("04"),
            (393, "THB"),
            (421, "90.00"),
            (519, "252.00"),
            (547, "DR"),
        ),
        *_line(373.5, (152, "SAMPLEVILLE")),
        *_line(391.0, (35, "Payments & Other Credits")),
        *_line(405.9, (152, "SampleDesk BBPS CC")),
        *_line(410.6, *_date("05"), (519, "700.00"), (547, "CR")),
        *_line(414.9, (152, "Payment/DP0000000000SAMPLE00")),
        *_line(572.8, (89, "Share your credit limit with"), (261, "Avail Quick Cash")),
    ]

    parsed = IdfcParser().parse(
        {"file": "statement.pdf", "pages": [{"page_number": 2, "words": words}]}
    )

    assert [
        (t.amount, t.narration, t.counterparty)
        for t in [*parsed.transactions, *parsed.payments_refunds]
    ] == [
        ("1,100.00", "SAMPLE TRAVEL PVT LT Interest Amount Amortization", None),
        ("99.00", "SGST", None),
        (
            "560.00",
            "SAMPLE MART-GATE T9 EAST, Sampletown SGD 8.00",
            "SAMPLE MART-GATE T9 EAST, Sampletown",
        ),
        (
            "2,170.00",
            "SAMPLE MART PLAZA, Sampletown SGD 31.00",
            "SAMPLE MART PLAZA, Sampletown",
        ),
        (
            "4,200.00",
            "SAMPLE ROAST RIVER S, SAMPLEVILLE THB 1500.00",
            "SAMPLE ROAST RIVER S, SAMPLEVILLE",
        ),
        (
            "252.00",
            "WWW.SAMPLE.COM*SAMPLE RIDE(AB, SAMPLEVILLE THB 90.00",
            "WWW.SAMPLE.COM*SAMPLE RIDE(AB, SAMPLEVILLE",
        ),
        ("700.00", "SampleDesk BBPS CC Payment/DP0000000000SAMPLE00", None),
    ]
