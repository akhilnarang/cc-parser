"""OneCard credit card statement parser.

OneCard issues its cards with several partner banks, such as BOBCARD One.
The OneCard app serves one statement layout for all of them:
- The title names the issuer and the period:
  "BOBCARD One Credit Card Statement (01 Jan 2099 - 31 Jan 2099)"
- The rows have no table. They are read from word positions. A row prints
  the merchant name over the date line, the rupee amount between them, and
  the fee lines and the foreign amount under it.
- A row amount includes its forex fee and GST.
- The rows print day and month only. The year comes from the period.
- The first page carries a summary illustration with the total due.
"""

import re
from datetime import date, timedelta
from typing import Any, NamedTuple

from cc_parser.parsers.adjustment_pairing import detect_adjustment_pairs
from cc_parser.parsers.base import StatementParser
from cc_parser.parsers.cards import (
    extract_card_from_filename,
    find_card_candidates,
    normalize_transaction_persons,
    split_by_transaction_type,
)
from cc_parser.parsers.extraction import group_words_into_lines
from cc_parser.parsers.models import ParsedStatement, StatementSummary, Transaction
from cc_parser.parsers.summary.grouping import (
    build_card_summaries,
    group_transactions_by_person,
)
from cc_parser.parsers.summary.reconciliation import build_reconciliation
from cc_parser.parsers.summary.totals import extract_due_date_from_pages
from cc_parser.parsers.tokens import (
    MONTH_ABBREVS,
    clean_space,
    format_amount,
    normalize_amount,
    normalize_token,
    parse_amount,
    parse_amount_token,
    sum_amounts,
    sum_points,
)
from cc_parser.parsers.transaction_id_generator import assign_transaction_ids

# The title names the issuer and prints the period:
# "BOBCARD One Credit Card Statement (01 Jan 2099 - 31 Jan 2099)".
_ONECARD_PERIOD_RE = re.compile(
    r"One\s+Credit\s+Card\s+Statement\s*\(\s*"
    r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s*[-–]\s*"
    r"(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s*\)",
    re.IGNORECASE,
)
# A OneCard row prints its fee lines under the merchant name:
# "Forex Fee = 1.00" and "GST @ 18% = 0.18". A merchant name has no "=".
_ONECARD_FEE_START = {"FOREX", "GST"}
# A OneCard category that marks money in.
_ONECARD_CREDIT_CATEGORY_RE = re.compile(r"REPAYMENT|REFUND|CASHBACK", re.IGNORECASE)
# The category column starts here. The narration column ends before it.
_ONECARD_CATEGORY_X = 240.0
# A row's merchant line and fee lines sit this close to its date line.
_ONECARD_ROW_REACH = 22.0
# A summary amount sits up to 4 points above its label.
_ONECARD_SUMMARY_Y_TOLERANCE = 6.0


class _OnecardPeriod(NamedTuple):
    """The statement period of a OneCard statement.

    Attributes:
        start: The first day.
        end: The last day.
    """

    start: date
    end: date


class _OnecardColumns(NamedTuple):
    """The column positions of a OneCard transaction table.

    Attributes:
        header_index: The index of the header line on the page.
        merchant: The x position of the merchant column.
        type: The x position of the transaction type column.
        points: The x position of the reward points column.
        amount: The x position of the amount column.
    """

    header_index: int
    merchant: float
    type: float
    points: float
    amount: float


class _OnecardRow(NamedTuple):
    """The fields of one OneCard row.

    Attributes:
        date: The row date as DD/MM/YYYY, or "" when it does not parse.
        narration: The merchant name.
        category: The spend category, such as "Repayments".
        amount: The rupee amount, fees included.
        points: The reward points.
    """

    date: str
    narration: str
    category: str
    amount: str | None
    points: str | None


class _OnecardAnchor(NamedTuple):
    """The date line of one OneCard row.

    Attributes:
        top: The doctop of the date line.
        date: The row date as DD/MM/YYYY, or "" when it does not parse.
    """

    top: float
    date: str


def _onecard_day(day: str, month: str, year: int) -> date | None:
    """Return the date of a day token, a month abbreviation and a year.

    Args:
        day: The day token, such as "3".
        month: The month abbreviation, such as "Dec".
        year: The year.

    Returns:
        The date, or None when the parts are not a date.
    """
    month_number = MONTH_ABBREVS.get(month.upper())
    if month_number is None:
        return None
    try:
        return date(year, int(month_number), int(day))
    except ValueError:
        return None


def _onecard_period(full_text: str) -> _OnecardPeriod | None:
    """Return the period of a OneCard statement.

    Args:
        full_text: The statement text.

    Returns:
        The period, or None when the text has no OneCard period title.
    """
    match = _ONECARD_PERIOD_RE.search(full_text)
    if not match:
        return None
    start_day, start_month, start_year, end_day, end_month, end_year = match.groups()
    start = _onecard_day(start_day, start_month, int(start_year))
    end = _onecard_day(end_day, end_month, int(end_year))
    if start is None or end is None or start > end:
        return None
    return _OnecardPeriod(start, end)


def _onecard_date(day: str, month: str, period: _OnecardPeriod) -> str:
    """Return a OneCard row date as DD/MM/YYYY.

    The row prints the day and month only. The year is the one that puts the
    date nearest the statement period.

    Args:
        day: The day token, such as "3".
        month: The month token, such as "Dec".
        period: The statement period.

    Returns:
        The date, or "" when the day and month are not a date.
    """
    candidates = [
        found
        for year in (period.start.year - 1, period.start.year, period.end.year)
        if (found := _onecard_day(day, month, year))
    ]
    if not candidates:
        return ""

    def distance(found: date) -> timedelta:
        if found < period.start:
            return period.start - found
        return max(found - period.end, timedelta(0))

    return min(candidates, key=distance).strftime("%d/%m/%Y")


def _onecard_columns(lines: list[list[dict[str, Any]]]) -> _OnecardColumns | None:
    """Find the transaction header of a OneCard page.

    Args:
        lines: The page words grouped into lines.

    Returns:
        The header position and the column positions, or None when the page
        has no transaction header.
    """
    for index, line in enumerate(lines):
        found = {str(w.get("text", "")): float(w["x0"]) for w in line}
        if "Merchant" not in found or "Amount" not in found:
            continue
        # "Transaction Type" and "Reward Points" start on the line above.
        for above in lines[max(0, index - 2) : index]:
            for word in above:
                if (text := str(word.get("text", ""))) in ("Transaction", "Reward"):
                    found[text] = float(word["x0"])
        if "Transaction" in found and "Reward" in found:
            return _OnecardColumns(
                header_index=index,
                merchant=found["Merchant"],
                type=found["Transaction"],
                points=found["Reward"],
                amount=found["Amount"],
            )
    return None


def _onecard_row(
    words: list[dict[str, Any]], anchor: _OnecardAnchor, columns: _OnecardColumns
) -> _OnecardRow:
    """Read the fields of one OneCard row.

    Args:
        words: The words of the row, without its date tokens.
        anchor: The date line of the row.
        columns: The column positions.

    Returns:
        The row fields.
    """
    narration: list[str] = []
    category: list[str] = []
    amount = points = None
    for line in group_words_into_lines(words):
        texts = [normalize_token(str(w.get("text", ""))) for w in line]
        fee_line = texts[0].upper() in _ONECARD_FEE_START and "=" in texts
        above = float(line[0]["doctop"]) < anchor.top - 3
        after_null = False
        for word, text in zip(line, texts, strict=True):
            x0 = float(word["x0"])
            if x0 >= columns.amount - 10 and text.lower() == "null":
                after_null = True
            elif x0 >= columns.amount - 10:
                # The amount after "null" is the foreign-currency amount.
                if not after_null and amount is None:
                    amount = parse_amount_token(text)
            elif x0 >= columns.points - 10:
                points = parse_amount_token(text) or points
            elif x0 >= columns.type - 5 or (fee_line and x0 < _ONECARD_CATEGORY_X):
                continue
            elif above or (not fee_line and x0 < _ONECARD_CATEGORY_X):
                narration.append(text)
            else:
                category.append(text)
    return _OnecardRow(
        date=anchor.date,
        narration=clean_space(" ".join(narration)),
        category=clean_space(" ".join(category)),
        amount=amount,
        points=points,
    )


def _onecard_page_rows(
    lines: list[list[dict[str, Any]]], columns: _OnecardColumns, period: _OnecardPeriod
) -> list[_OnecardRow]:
    """Read the rows of one OneCard page.

    Each word goes to the nearest date line, so a merchant line above and
    the fee lines below join their own row.

    Args:
        lines: The page words grouped into lines.
        columns: The column positions of the page.
        period: The statement period.

    Returns:
        The rows in page order.
    """
    anchors: list[_OnecardAnchor] = []
    body: list[dict[str, Any]] = []
    for line in lines[columns.header_index + 1 :]:
        texts = [str(w.get("text", "")) for w in line]
        if "IMPORTANT" in texts and "INFORMATION" in texts:
            break
        if (
            len(line) >= 2
            and re.fullmatch(r"\d{1,2}", texts[0])
            and texts[1].upper() in MONTH_ABBREVS
            and float(line[0]["x0"]) < columns.merchant
        ):
            date = _onecard_date(texts[0], texts[1], period)
            anchors.append(_OnecardAnchor(float(line[0]["doctop"]), date))
            body.extend(line[2:])
        else:
            body.extend(line)
    row_words: list[list[dict[str, Any]]] = [[] for _ in anchors]
    for word in body:
        top = float(word["doctop"])
        distances = [abs(anchor.top - top) for anchor in anchors]
        if distances and min(distances) <= _ONECARD_ROW_REACH:
            row_words[distances.index(min(distances))].append(word)
    return [
        _onecard_row(words, anchor, columns)
        for anchor, words in zip(anchors, row_words, strict=True)
    ]


def _extract_onecard_transactions(
    pages: list[dict[str, Any]], full_text: str
) -> tuple[list[Transaction], dict[str, Any]]:
    """Parse the rows of a statement in the OneCard app layout.

    Each row prints the merchant name over the date line, the rupee amount
    between them, and the fee lines and the foreign amount under it. The
    rupee amount includes the forex fee and its GST.

    Args:
        pages: The extracted statement pages.
        full_text: The statement text, for the period title.

    Returns:
        The rows and debug details. No rows when the layout does not match.
    """
    debug: dict[str, Any] = {"onecard_layout": False, "rejected_rows": []}
    period = _onecard_period(full_text)
    if period is None:
        return [], debug
    debug["onecard_layout"] = True
    transactions: list[Transaction] = []
    for page in pages:
        lines = group_words_into_lines(page.get("words") or [])
        columns = _onecard_columns(lines)
        if columns is None:
            continue
        for row in _onecard_page_rows(lines, columns, period):
            if not row.amount or not row.date or not row.narration:
                debug["rejected_rows"].append(row._asdict())
                continue
            is_credit = bool(_ONECARD_CREDIT_CATEGORY_RE.search(row.category))
            transactions.append(
                Transaction(
                    date=row.date,
                    narration=row.narration,
                    amount=normalize_amount(row.amount),
                    reward_points=row.points,
                    transaction_type="credit" if is_credit else "debit",
                    credit_reasons="onecard_category" if is_credit else None,
                    counterparty=row.narration,
                )
            )
    debug["transaction_count"] = len(transactions)
    return transactions, debug


def _onecard_summary_amount(words: list[dict[str, Any]], label: str) -> str | None:
    """Return the amount printed on the line of a summary label.

    Args:
        words: The words of the first page.
        label: The label words, such as "Opening Balance".

    Returns:
        The amount, or None when the label or its amount is missing.
    """
    parts = label.split()
    for line in group_words_into_lines(words, y_tolerance=_ONECARD_SUMMARY_Y_TOLERANCE):
        texts = [str(w.get("text", "")) for w in line]
        for start in range(len(texts) - len(parts) + 1):
            if texts[start : start + len(parts)] != parts:
                continue
            for word in line[start + len(parts) :]:
                amount = parse_amount_token(normalize_token(str(word.get("text", ""))))
                if amount:
                    return normalize_amount(amount)
    return None


def _extract_onecard_summary(pages: list[dict[str, Any]]) -> StatementSummary:
    """Read the statement illustration of a OneCard app statement.

    The rows include their forex fees, so the purchases are the spends plus
    the fees and charges. A new EMI and a payment with points reduce the due
    like a repayment.

    Args:
        pages: The extracted statement pages.

    Returns:
        The summary, or an empty one when a field is missing.
    """
    words = (pages[0].get("words") or []) if pages else []
    opening, spends, interest, fees, repaid = (
        _onecard_summary_amount(words, label)
        for label in (
            "Opening Balance",
            "Spends",
            "Interest Charges",
            "Fees & Charges",
            "Repayments & Refunds",
        )
    )
    if opening is None or spends is None or interest is None:
        return StatementSummary()
    if fees is None or repaid is None:
        return StatementSummary()
    purchases = format_amount(parse_amount(spends) + parse_amount(fees))
    repaid = format_amount(
        sum(
            (
                parse_amount(_onecard_summary_amount(words, label) or "0")
                for label in ("New EMI", "Paid via points")
            ),
            parse_amount(repaid),
        )
    )
    return StatementSummary(
        summary_amount_candidates=[opening, repaid, purchases],
        previous_statement_dues=opening,
        payments_credits_received=repaid,
        purchases_debit=purchases,
        finance_charges=interest,
    )


def _onecard_name(words: list[dict[str, Any]]) -> str | None:
    """Return the cardholder name under the "Full Name" label.

    The label shares its line with "Opening Balance". The name sits on a
    later line, left of that column. A line in brackets is a sub-label.

    Args:
        words: The words of the first page.

    Returns:
        The name, or None when the label is missing.
    """
    lines = group_words_into_lines(words, y_tolerance=_ONECARD_SUMMARY_Y_TOLERANCE)
    for index, line in enumerate(lines):
        texts = [str(w.get("text", "")) for w in line]
        if texts[:2] != ["Full", "Name"] or len(line) < 3:
            continue
        # The next column starts at "Opening Balance". Without it the name
        # column has no right edge, so a right-column label could pass as one.
        right = min(float(w["x0"]) for w in line[2:])
        for below in lines[index + 1 : index + 4]:
            name = [str(w.get("text", "")) for w in below if float(w["x0"]) < right]
            if (
                name
                and not name[0].startswith("(")
                and not parse_amount_token(normalize_token(name[0]))
            ):
                return clean_space(" ".join(name))
        return None
    return None


class OnecardParser(StatementParser):
    """Parser entrypoint for OneCard app statements of any partner bank."""

    bank = "onecard"

    def __init__(self) -> None:
        self._last_txn_debug: dict[str, Any] | None = None
        self._last_transactions: list[Transaction] | None = None

    def parse(self, raw_data: dict[str, Any]) -> ParsedStatement:
        pages = raw_data.get("pages", [])
        full_text = "\n".join(str(page.get("text", "")) for page in pages)
        first_words = (pages[0].get("words") or []) if pages else []

        name = _onecard_name(first_words)
        candidates = find_card_candidates(full_text)
        card_number = (candidates[0] if candidates else None) or (
            extract_card_from_filename(str(raw_data.get("file", "")))
        )

        transactions, txn_debug = _extract_onecard_transactions(pages, full_text)
        self._last_txn_debug = txn_debug
        self._last_transactions = transactions

        if card_number:
            for txn in transactions:
                if not txn.card_number:
                    txn.card_number = card_number
        normalize_transaction_persons(transactions, name)

        debit_transactions, credit_transactions = split_by_transaction_type(
            transactions
        )
        debit_transactions = assign_transaction_ids(debit_transactions, self.bank)
        credit_transactions = assign_transaction_ids(credit_transactions, self.bank)
        adjustment_pairs = detect_adjustment_pairs(
            debit_transactions, credit_transactions, self.bank
        )

        card_summaries, overall_total = build_card_summaries(debit_transactions, name)
        person_groups = group_transactions_by_person(debit_transactions, name)

        statement_total_amount_due = _onecard_summary_amount(
            first_words, "Total Amount Due"
        )
        reconciliation = build_reconciliation(
            statement_total_amount_due,
            debit_transactions,
            credit_transactions,
            _extract_onecard_summary(pages),
        )

        return ParsedStatement(
            file=str(raw_data.get("file", "")),
            bank=self.bank,
            name=name,
            card_number=card_number,
            due_date=extract_due_date_from_pages(pages),
            statement_total_amount_due=statement_total_amount_due,
            card_summaries=card_summaries,
            overall_total=overall_total,
            person_groups=person_groups,
            payments_refunds=credit_transactions,
            payments_refunds_total=format_amount(sum_amounts(credit_transactions)),
            possible_adjustment_pairs=adjustment_pairs,
            overall_reward_points=str(int(sum_points(debit_transactions))),
            reward_points_balance=None,
            transactions=debit_transactions,
            reconciliation=reconciliation,
        )

    def build_debug(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        pages = raw_data.get("pages", [])
        if self._last_txn_debug is not None and self._last_transactions is not None:
            txn_debug = self._last_txn_debug
            transactions = self._last_transactions
        else:
            full_text = "\n".join(str(page.get("text", "")) for page in pages)
            transactions, txn_debug = _extract_onecard_transactions(pages, full_text)
        return {
            "bank": self.bank,
            "stats": {
                "page_count": len(pages),
                "transactions_parsed": len(transactions),
                "credit_transactions": len(
                    [t for t in transactions if t.transaction_type == "credit"]
                ),
                "debit_transactions": len(
                    [t for t in transactions if t.transaction_type != "credit"]
                ),
                "onecard_layout": txn_debug.get("onecard_layout", False),
                "rejected_rows": len(txn_debug.get("rejected_rows", [])),
            },
            "card_from_filename": extract_card_from_filename(
                str(raw_data.get("file", ""))
            ),
            "txn_debug": txn_debug,
        }
