"""A OneCard app statement is detected and parses its rows."""

from typing import Any

from cc_parser.parsers.factory import get_parser


def _line(top: float, x0: float, text: str) -> list[dict[str, Any]]:
    """Build the extractor words of one text run, 20 points apart."""
    return [
        {"text": word, "x0": x0 + offset * 20, "top": top, "doctop": top}
        for offset, word in enumerate(text.split())
    ]


def test_onecard_layout_reads_rows_fees_and_summary() -> None:
    """Detect the statement and read the name, a late-posted repayment, a
    forex spend and the summary.

    The repayment is dated before the period, so it takes the year before.
    The spend prints its merchant above the date line and its fee lines and
    foreign amount below it. The page text puts "Cr" after the repayment
    amount, which must not be read as the total due.
    """
    title = "BOBCARD One Credit Card Statement (05 Jan 2099 - 04 Feb 2099)"
    words = [
        *_line(90, 80, title),
        *_line(200, 42, "Full Name"),
        *_line(200, 250, "Opening Balance"),
        *_line(212, 250, "(as on 05 Jan 2099)"),
        *_line(215, 42, "Pat Holder"),
        *_line(196.2, 600, "50.00"),
        *_line(230, 250, "Spends"),
        *_line(226.2, 600, "1,000.00"),
        *_line(260, 250, "Interest Charges"),
        *_line(256.2, 600, "0.00"),
        *_line(290, 250, "Fees & Charges"),
        *_line(286.2, 600, "11.80"),
        *_line(320, 250, "Repayments & Refunds"),
        *_line(316.2, 600, "50.00"),
        *_line(350, 250, "Total Amount Due"),
        *_line(350, 600, "1,011.80"),
        *_line(500, 326, "Transaction"),
        *_line(500, 489, "Reward"),
        *_line(507, 42, "Date"),
        *_line(507, 83, "Merchant Name"),
        *_line(507, 576, "Amount (Rs.)"),
        *_line(513, 326, "Type"),
        *_line(513, 489, "Points"),
        *_line(545, 42, "31 Dec"),
        *_line(545, 83, "Paid Via Netbanking"),
        *_line(545, 606, "50.00"),
        *_line(547, 250, "Repayments"),
        *_line(578, 83, "Crunch Store"),
        *_line(586, 606, "1,011.80"),
        *_line(592, 42, "02 Feb"),
        *_line(592, 83, "Forex Fee = 10.00"),
        *_line(592, 326, "POS"),
        *_line(593, 250, "Shopping"),
        *_line(593, 418, "Elsewhere"),
        *_line(593, 489, "20.00"),
        *_line(606, 83, "GST @ 18% = 1.80"),
        *_line(606, 601, "null 12.00"),
        *_line(700, 83, "IMPORTANT INFORMATION"),
    ]
    text = (
        f"{title}\nTotal Amount Due\n1,011.80\n"
        "31 Dec Paid Via Netbanking 50.00\nCrunch Store"
    )
    raw = {"file": "statement.pdf", "pages": [{"text": text, "words": words}]}

    parsed = get_parser("auto", raw).parse(raw)
    assert (parsed.bank, parsed.name) == ("onecard", "Pat Holder")

    debits = [
        (t.date, t.narration, t.amount, t.reward_points) for t in parsed.transactions
    ]
    credits = [(t.date, t.narration, t.amount) for t in parsed.payments_refunds]
    assert debits == [("02/02/2099", "Crunch Store", "1,011.80", "20.00")]
    assert credits == [("31/12/2098", "Paid Via Netbanking", "50.00")]
    assert parsed.statement_total_amount_due == "1,011.80"
    assert parsed.reconciliation.smart_delta == "0.00"
    assert parsed.reconciliation.delta_statement_vs_header_estimate == "0.00"
