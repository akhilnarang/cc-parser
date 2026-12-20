"""A BOBCARD One statement in the OneCard app layout parses its rows."""

from typing import Any

from cc_parser.parsers.bob import BobParser


def _line(top: float, x0: float, text: str) -> list[dict[str, Any]]:
    """Build the extractor words of one text run, 20 points apart."""
    return [
        {"text": word, "x0": x0 + offset * 20, "top": top, "doctop": top}
        for offset, word in enumerate(text.split())
    ]


def test_onecard_layout_reads_rows_fees_and_summary() -> None:
    title = "BOBCARD One Credit Card Statement (20 Dec 2098 - 19 Jan 2099)"
    words = [
        *_line(90, 80, title),
        *_line(200, 250, "Opening Balance"),
        *_line(200, 600, "50.00"),
        *_line(230, 250, "Spends"),
        *_line(230, 600, "1,000.00"),
        *_line(260, 250, "Interest Charges"),
        *_line(260, 600, "0.00"),
        *_line(290, 250, "Fees & Charges"),
        *_line(290, 600, "11.80"),
        *_line(320, 250, "Repayments & Refunds"),
        *_line(320, 600, "50.00"),
        *_line(500, 326, "Transaction"),
        *_line(500, 489, "Reward"),
        *_line(507, 42, "Date"),
        *_line(507, 83, "Merchant Name"),
        *_line(507, 576, "Amount (Rs.)"),
        *_line(513, 326, "Type"),
        *_line(513, 489, "Points"),
        # A repayment prints its narration on the date line.
        *_line(545, 42, "21 Dec"),
        *_line(545, 83, "Paid Via Netbanking"),
        *_line(545, 606, "50.00"),
        *_line(547, 250, "Repayments"),
        # A forex spend prints its merchant above and its fees below.
        *_line(578, 83, "Sample Store"),
        *_line(586, 606, "1,011.80"),
        *_line(592, 42, "02 Jan"),
        *_line(592, 83, "Forex Fee = 10.00"),
        *_line(592, 326, "POS"),
        *_line(593, 250, "Shopping"),
        *_line(593, 418, "Elsewhere"),
        *_line(593, 489, "20.00"),
        *_line(606, 83, "GST @ 18% = 1.80"),
        *_line(606, 601, "null 12.00"),
        *_line(700, 83, "IMPORTANT INFORMATION"),
    ]
    text = f"{title}\nTotal Amount Due\n1,011.80"
    raw = {"file": "statement.pdf", "pages": [{"text": text, "words": words}]}

    parsed = BobParser().parse(raw)

    debits = [
        (t.date, t.narration, t.amount, t.reward_points) for t in parsed.transactions
    ]
    credits = [(t.date, t.narration, t.amount) for t in parsed.payments_refunds]
    assert debits == [("02/01/2099", "Sample Store", "1,011.80", "20.00")]
    assert credits == [("21/12/2098", "Paid Via Netbanking", "50.00")]
    assert parsed.reconciliation.smart_delta == "0.00"
