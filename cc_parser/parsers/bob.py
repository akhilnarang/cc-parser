"""BOB (Bank of Baroda / BOBCARD) credit card statement parser.

BOB statements differ from other banks in several ways:
- Transaction table packs ALL rows into a single table row with
  newline-separated values per cell (7 columns)
- Amount column has explicit "CR" / "DR" suffix per entry
- Member header appears as the first line in the particulars column,
  matching the pattern: ``NAME (PRIMARY|ADDON CARD - XXXX)``
- Due date is in DD/MM/YYYY format near "Payment Due Date"
- Card number format: ``NNNNNNXXXXXXNNNN`` (6 known + 6 masked + 4 known)
- Reward points balance from Reward Points Summary "Closing Balance"
- finance_charges is not separately broken out (None)
- Detected via "BOBCARD" in statement text
- A statement from the OneCard app has no such table. Its rows are read
  from word positions instead (see ``_extract_onecard_transactions``).

The parsing strategy:
1. Use pdfplumber table data (column 6, amount+CR/DR) as the transaction anchor
2. Align dates (column 0) 1:1 with amounts
3. Strip the member-header first line from particulars (column 2)
4. Align reward points from table column 3 with DR transactions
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
from cc_parser.parsers.summary.totals import (
    extract_due_date_from_pages,
    extract_name,
)
from cc_parser.parsers.tokens import (
    MONTH_ABBREVS,
    clean_space,
    format_amount,
    normalize_amount,
    normalize_token,
    parse_amount,
    parse_amount_token,
    parse_date,
    parse_date_token,
    sum_amounts,
    sum_points,
)
from cc_parser.parsers.transaction_id_generator import assign_transaction_ids

# Regex for the BOB member header line inside the particulars column.
# Matches: "FIRSTNAME LASTNAME (PRIMARY CARD - 1234)" or "(ADDON CARD - 5678)"
_MEMBER_HEADER_RE = re.compile(
    r"^(.+?)\s*\(\s*(PRIMARY|ADDON)\s+CARD\s*[-–]\s*(\d{4})\s*\)$",
    re.IGNORECASE,
)

# A UPI spend narration starts with the rail: "UPI-SAMPLE STORE".
_UPI_PREFIX_RE = re.compile(r"^UPI-", re.IGNORECASE)
# A card spend narration ends with the ISO numeric country code: "SAMPLESTORE 356".
_COUNTRY_CODE_SUFFIX_RE = re.compile(r"\s+356$")

# BOB amount-with-suffix regex: "50,000.00 CR", "2,018.00DR", "₹ 1,000.00 DR"
_AMOUNT_CRDR_RE = re.compile(
    r"^[₹`]?\s*([\d,]+\.\d{2})\s*(CR|DR)\s*$",
    re.IGNORECASE,
)

# A date cell that uses dashes or dots in place of slashes.
_SEPARATED_DATE_RE = re.compile(r"\d{1,2}[-.]\d{1,2}[-.]\d{4}")

# The OneCard app layout prints the period in its title:
# "BOBCARD One Credit Card Statement (01 Jan 2099 - 31 Jan 2099)".
_ONECARD_PERIOD_RE = re.compile(
    r"BOBCARD\s+One\s+Credit\s+Card\s+Statement\s*\(\s*"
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


def _parse_separated_date(value: str) -> str | None:
    """Normalize a dashed or dotted date cell to ``DD/MM/YYYY``.

    Args:
        value: One date cell line.

    Returns:
        The date as ``DD/MM/YYYY``, or None when the cell is not a date.
    """
    if not _SEPARATED_DATE_RE.fullmatch(value.strip()):
        return None
    return parse_date(value.strip())


def _extract_bob_name(full_text: str) -> str | None:
    """Extract cardholder name from BOB statement.

    BOB prints the name with an honorific followed by a period
    (e.g. ``MR. FIRSTNAME LASTNAME``).  The shared ``extract_name`` function
    handles bare honorifics; this function adds BOB-specific handling for
    the dotted form ``MR.``/``MRS.``/``MS.``/``DR.``.
    """
    # Try shared extractor first (handles bare "MR FIRSTNAME LASTNAME")
    result = extract_name(full_text)
    if result:
        return result

    # BOB-specific: honorific with trailing period, e.g. "MR. FIRSTNAME LASTNAME"
    honorifics_dotted = {"MR.", "MRS.", "MS.", "MISS.", "DR."}
    for raw_line in full_text.splitlines():
        line = clean_space(raw_line)
        if not line:
            continue
        parts = line.split()
        if len(parts) < 3 or len(parts) > 6:
            continue
        if parts[0].upper() not in honorifics_dotted:
            continue
        tail = parts[1:]
        if all(re.fullmatch(r"[A-Za-z][A-Za-z.'-]*", token) for token in tail):
            return " ".join(tail).upper()

    return None


def _extract_bob_card_number(full_text: str) -> str | None:
    """Extract masked card number from BOB statement.

    BOB format: ``NNNNNNXXXXXXNNNN`` (6 known + 6 masked + 4 known).
    """
    # Look for the BOB-specific inline pattern near "Card No"
    match = re.search(
        r"Card\s+No[:\s]+([0-9X]{6,7}X{4,8}[0-9]{4})",
        full_text,
        flags=re.IGNORECASE,
    )
    if match:
        raw = match.group(1).upper()
        candidates = find_card_candidates(raw)
        if candidates:
            return candidates[0]
        # Build a masked version directly if find_card_candidates doesn't catch it
        return raw

    # Fall back to generic card detection
    candidates = find_card_candidates(full_text)
    return candidates[0] if candidates else None


def _extract_bob_due_date(full_text: str, pages: list[dict[str, Any]]) -> str | None:
    """Extract due date from BOB statement.

    BOB puts the due date in DD/MM/YYYY format near "Payment Due Date".
    First tries inline regex on full text, then uses page-level word search.
    """
    # Inline match on full text — BOB uses DD/MM/YYYY format
    match = re.search(
        r"Payment\s+Due\s+Date\s*[:\-]?\s*(\d{2}/\d{2}/\d{4})",
        full_text,
        flags=re.IGNORECASE,
    )
    if match:
        return match.group(1)

    # Page-level word search (handles next-line layout)
    result = extract_due_date_from_pages(pages)
    if result:
        return result

    # Broad search: find "Payment Due Date" then next DD/MM/YYYY within 200 chars
    upper = full_text.upper()
    start = upper.find("PAYMENT DUE DATE")
    if start != -1:
        segment = full_text[start : start + 200]
        date_match = re.search(r"\d{2}/\d{2}/\d{4}", segment)
        if date_match:
            return date_match.group(0)

    return None


def _extract_bob_total_amount_due(full_text: str) -> str | None:
    """Extract total amount due from BOB statement.

    BOB format: ``₹ 13,797.01DR`` — the rupee symbol may be present and
    "DR" (or "CR") may be appended directly to the amount without a space.

    We prefer the amount with an explicit DR/CR suffix (the actual total)
    over a bare amount (which is usually the minimum amount due).
    """
    upper = full_text.upper()
    start = upper.find("TOTAL AMOUNT DUE")
    if start == -1:
        return None

    segment = full_text[start : start + 400]

    # Prefer amount with explicit DR/CR suffix — that's the actual total
    amount_match = re.search(
        r"[₹`]?\s*([\d,]+\.\d{2})\s*(DR|CR)",
        segment,
        flags=re.IGNORECASE,
    )
    if amount_match:
        amt = normalize_amount(amount_match.group(1))
        # CR suffix means credit balance (user is owed money) — negate
        if amount_match.group(2).upper() == "CR":
            return f"-{amt}"
        return amt

    # Fallback: bare amount (no DR/CR suffix)
    amount_match = re.search(
        r"[₹`]?\s*([\d,]+\.\d{2})",
        segment,
    )
    if amount_match:
        return normalize_amount(amount_match.group(1))

    return None


def _parse_amount_crdr(cell: str) -> tuple[str | None, str | None]:
    """Parse a BOB amount cell like '50,000.00 CR' into (amount, 'CR'|'DR').

    Returns (None, None) on failure.
    """
    cell = clean_space(cell)
    m = _AMOUNT_CRDR_RE.match(cell)
    if not m:
        return None, None
    amount_raw = m.group(1)
    suffix = m.group(2).upper()
    return normalize_amount(amount_raw), suffix


def _is_bob_transaction_table(table: list[list[Any]]) -> bool:
    """Check whether a pdfplumber table looks like a BOB transaction table."""
    if not table or len(table) < 2:
        return False
    row0 = table[0]
    if row0 and isinstance(row0[0], str) and "TRANSACTION" in row0[0].upper():
        return True
    for row in table[1:]:
        if (
            len(row) >= 7
            and isinstance(row[0], str)
            and "\n" in row[0]
            and re.search(r"\d{2}/\d{2}/\d{4}", row[0])
        ):
            return True
    return False


def _find_all_bob_transaction_tables(
    pages: list[dict[str, Any]],
) -> list[tuple[list[list[Any]], int]]:
    """Find all transaction tables across all pages.

    BOB statements can split transaction tables across multiple pages.
    Returns list of (table_rows, page_index) tuples.
    """
    results: list[tuple[list[list[Any]], int]] = []
    for page_idx, page in enumerate(pages):
        tables = page.get("tables") or []
        for table in tables:
            if _is_bob_transaction_table(table):
                results.append((table, page_idx))
    return results


def _bob_counterparty(narration: str) -> str | None:
    """Return the payee name from a BOB narration.

    The narration keeps the rail prefix and the country code. These are not
    part of the payee name, so this removes them.

    Args:
        narration: The cleaned narration of one transaction.

    Returns:
        The payee name, or None when nothing remains.
    """
    name = _COUNTRY_CODE_SUFFIX_RE.sub("", _UPI_PREFIX_RE.sub("", narration)).strip()
    return name or None


def _split_nonempty(cell: str | None) -> list[str]:
    """Split a newline-packed table cell into non-empty stripped lines."""
    if not cell:
        return []
    return [line.strip() for line in cell.split("\n") if line.strip()]


def _extract_bob_transactions(
    pages: list[dict[str, Any]],
) -> tuple[list[Transaction], dict[str, Any]]:
    """Parse transactions from BOB statement pages.

    Uses the pdfplumber table data as primary source:
    - Column 0: newline-packed dates (DD/MM/YYYY)
    - Column 2: newline-packed particulars (first line may be member header)
    - Column 6: newline-packed amounts with CR/DR suffix (authoritative count)

    Word-level extraction is used for reward points alignment.
    """
    debug: dict[str, Any] = {
        "table_found": False,
        "transaction_count": 0,
        "detected_members": [],
        "rejected_rows": [],
        "table_page_indices": [],
    }

    all_tables = _find_all_bob_transaction_tables(pages)
    if not all_tables:
        return [], debug

    debug["table_found"] = True
    debug["table_page_indices"] = [idx for _, idx in all_tables]

    all_transactions: list[Transaction] = []

    for table, page_idx in all_tables:
        # Find data rows: rows with newline-packed amounts in the last column.
        for row in table[1:]:  # skip row 0 (header)
            if not row or len(row) < 7:
                continue
            last_cell = row[6] or ""
            if not (
                isinstance(last_cell, str)
                and re.search(
                    r"\d{1,3}(?:,\d{3})*\.\d{2}\s*(?:CR|DR)",
                    last_cell,
                    re.IGNORECASE,
                )
            ):
                continue

            # Parse amounts from this data row
            amounts_raw = _split_nonempty(row[6] if len(row) > 6 else None)
            parsed_amounts: list[tuple[str, str]] = []
            for raw in amounts_raw:
                amt, suffix = _parse_amount_crdr(raw)
                if amt and suffix:
                    parsed_amounts.append((amt, suffix))
                else:
                    debug["rejected_rows"].append(
                        {"reason": "bad_amount_cell", "raw": raw}
                    )

            txn_count = len(parsed_amounts)
            if txn_count == 0:
                continue

            # Parse dates
            dates_raw = _split_nonempty(row[0] if len(row) > 0 else None)
            dates: list[str] = []
            for d in dates_raw:
                dates.append(parse_date_token(d) or _parse_separated_date(d) or "")
            while len(dates) < txn_count:
                dates.append("")
            dates = dates[:txn_count]

            # Parse particulars — scan ALL lines for member headers, not just
            # the first. This handles add-on card sections mid-table.
            particulars_raw = _split_nonempty(row[2] if len(row) > 2 else None)
            current_member: str | None = None
            narrations: list[str] = []

            for line in particulars_raw:
                hdr_match = _MEMBER_HEADER_RE.match(line)
                if hdr_match:
                    current_member = clean_space(hdr_match.group(1)).upper()
                    _ = hdr_match.group(3)  # card suffix (reserved for future use)
                    if current_member not in debug["detected_members"]:
                        debug["detected_members"].append(current_member)
                else:
                    narrations.append(line)

            while len(narrations) < txn_count:
                narrations.append("")
            narrations = narrations[:txn_count]

            # Build reward points map
            rp_raw = _split_nonempty(row[3] if len(row) > 3 else None)
            dr_count = sum(1 for _, s in parsed_amounts if s == "DR")
            reward_map: dict[int, str] = {}
            if rp_raw and len(rp_raw) == dr_count:
                rp_cursor = 0
                for i, (_, suffix) in enumerate(parsed_amounts):
                    if suffix == "DR" and rp_cursor < len(rp_raw):
                        reward_map[i] = rp_raw[rp_cursor]
                        rp_cursor += 1
            elif rp_raw:
                debug["rejected_rows"].append(
                    {
                        "reason": "reward_points_count_mismatch",
                        "rp_count": len(rp_raw),
                        "dr_count": dr_count,
                    }
                )

            # Build transaction objects
            for i, (amt, suffix) in enumerate(parsed_amounts):
                date_val = dates[i] if i < len(dates) else ""
                narration = narrations[i] if i < len(narrations) else ""
                narration = clean_space(narration) if narration else ""
                is_credit = suffix == "CR"
                reward_points = reward_map.get(i)
                counterparty = _bob_counterparty(narration) if narration else None

                if not narration:
                    debug["rejected_rows"].append(
                        {
                            "reason": "empty_narration",
                            "index": i,
                            "date": date_val,
                            "amount": amt,
                        }
                    )
                    narration = "UNKNOWN"

                all_transactions.append(
                    Transaction(
                        date=date_val,
                        narration=narration,
                        amount=amt,
                        reward_points=reward_points,
                        card_number=None,
                        person=current_member,
                        transaction_type="credit" if is_credit else "debit",
                        credit_reasons="bob_cr_suffix" if is_credit else None,
                        counterparty=counterparty,
                    )
                )

    debug["transaction_count"] = len(all_transactions)
    return all_transactions, debug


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


def _extract_bob_account_summary(
    pages: list[dict[str, Any]],
) -> StatementSummary:
    """Extract Account Summary values from BOB statement.

    BOB Account Summary table layout (4 columns):
      Opening Balance | Payment/Credits | New Purchases/Debits | Closing Balance

    Amounts appear as "₹ 54,003.36" with optional rupee prefix.
    """
    for page in pages[:3]:
        tables = page.get("tables") or []
        for table in tables:
            if not table:
                continue
            # Look for a table that has "Opening Balance" or "Payment" in headers
            # or has a row with 4 amount-like values
            for row_idx, row in enumerate(table):
                if not row:
                    continue
                # Check if this looks like the account summary header row
                joined = " ".join(str(cell).upper() for cell in row if cell)
                if ("OPENING" in joined and "BALANCE" in joined) or (  # noqa: SIM102
                    "PAYMENT" in joined and "CREDIT" in joined and "PURCHASE" in joined
                ):
                    # The data row is the next row
                    if row_idx + 1 < len(table):
                        data_row = table[row_idx + 1]
                        amounts = []
                        for cell in data_row:
                            if not cell:
                                continue
                            cell_str = str(cell)
                            # Strip rupee symbol and extract amount
                            amt_match = re.search(r"([\d,]+\.\d{2})", cell_str)
                            if amt_match:
                                amounts.append(normalize_amount(amt_match.group(1)))
                        if len(amounts) >= 4:
                            return StatementSummary(
                                summary_amount_candidates=amounts,
                                previous_statement_dues=amounts[0],
                                payments_credits_received=amounts[1],
                                purchases_debit=amounts[2],
                                finance_charges=None,  # BOB doesn't break this out
                                equation_tail=amounts[3],
                            )

    # Fallback: scan page text for the summary amounts
    for page in pages[:3]:
        words = page.get("words") or []
        if not words:
            continue
        page_text = " ".join(str(w.get("text", "")) for w in words).upper()
        if "OPENING BALANCE" not in page_text and "ACCOUNT SUMMARY" not in page_text:
            continue

        lines = group_words_into_lines(words)
        for i, line_words in enumerate(lines):
            tokens = [normalize_token(str(w.get("text", ""))) for w in line_words]
            joined = clean_space(" ".join(tokens)).upper()
            if "OPENING" in joined and "BALANCE" in joined:
                # Collect amounts from this line and nearby lines
                candidate_amounts: list[str] = []
                for offset in range(5):
                    scan_idx = i + offset
                    if scan_idx >= len(lines):
                        break
                    for w in lines[scan_idx]:
                        t = normalize_token(str(w.get("text", "")))
                        amt = parse_amount_token(t)
                        if amt:
                            candidate_amounts.append(normalize_amount(amt))
                if len(candidate_amounts) >= 4:
                    return StatementSummary(
                        summary_amount_candidates=candidate_amounts[:4],
                        previous_statement_dues=candidate_amounts[0],
                        payments_credits_received=candidate_amounts[1],
                        purchases_debit=candidate_amounts[2],
                        finance_charges=None,
                        equation_tail=candidate_amounts[3],
                    )

    return StatementSummary()


def _extract_bob_reward_points_balance(full_text: str) -> str | None:
    """Extract reward points closing balance from BOB statement.

    BOB Reward Points Summary section has a line like:
    ``5097 2035 0 7132`` where the last number is the closing balance.
    The section is labelled "Reward Points Summary" and has sub-labels
    "Opening", "Earned", "Redeemed", "Closing Balance".

    The layout puts "Closing Balance" on one line and the actual values
    (``5097 2035 0 7132``) on the next line. We find the 4-integer line
    near "Reward Points" and take the last value.
    """
    rp_start = full_text.upper().find("REWARD POINTS")
    if rp_start != -1:
        segment = full_text[rp_start : rp_start + 500]
        # Find a line with exactly 4 space-separated integers:
        # Opening Earned Redeemed Closing — take the last one.
        # Skip lines with "(cid:" which contain CID codes from Hindi text.
        for line in segment.splitlines():
            if "(cid:" in line.lower():
                continue
            nums = re.findall(r"\b\d+\b", line)
            if len(nums) == 4:
                return nums[3]

    return None


class BobParser(StatementParser):
    """Parser entrypoint for Bank of Baroda (BOBCARD) statements."""

    bank = "bob"

    def __init__(self) -> None:
        self._last_txn_debug: dict[str, Any] | None = None
        self._last_transactions: list[Transaction] | None = None

    def parse(self, raw_data: dict[str, Any]) -> ParsedStatement:
        pages = raw_data.get("pages", [])
        full_text = "\n".join(str(page.get("text", "")) for page in pages)

        name = _extract_bob_name(full_text)
        card_number = _extract_bob_card_number(full_text) or extract_card_from_filename(
            str(raw_data.get("file", ""))
        )

        transactions, txn_debug = _extract_bob_transactions(pages)
        onecard = False
        if not transactions:
            onecard_transactions, onecard_debug = _extract_onecard_transactions(
                pages, full_text
            )
            if onecard := onecard_debug["onecard_layout"]:
                transactions = onecard_transactions
                txn_debug = {**txn_debug, **onecard_debug}
        self._last_txn_debug = txn_debug
        self._last_transactions = transactions

        # Fill in card number for transactions missing it
        if card_number:
            for txn in transactions:
                if not txn.card_number:
                    txn.card_number = card_number

        # Fix invalid person labels
        normalize_transaction_persons(transactions, name)

        debit_transactions, credit_transactions = split_by_transaction_type(
            transactions
        )

        # Assign transaction IDs
        debit_transactions = assign_transaction_ids(debit_transactions, self.bank)
        credit_transactions = assign_transaction_ids(credit_transactions, self.bank)

        # Detect adjustment pairs
        adjustment_pairs = detect_adjustment_pairs(
            debit_transactions, credit_transactions, self.bank
        )

        card_summaries, overall_total = build_card_summaries(debit_transactions, name)
        person_groups = group_transactions_by_person(debit_transactions, name)

        credit_total = sum_amounts(credit_transactions)
        overall_reward_points = sum_points(debit_transactions)

        due_date = _extract_bob_due_date(full_text, pages)
        statement_total_amount_due = (
            _onecard_summary_amount(
                (pages[0].get("words") or []) if pages else [], "Total Amount Due"
            )
            if onecard
            else _extract_bob_total_amount_due(full_text)
        )
        summary_fields = (
            _extract_onecard_summary(pages)
            if onecard
            else _extract_bob_account_summary(pages)
        )
        reconciliation = build_reconciliation(
            statement_total_amount_due,
            debit_transactions,
            credit_transactions,
            summary_fields,
        )

        reward_points_balance = _extract_bob_reward_points_balance(full_text)

        return ParsedStatement(
            file=str(raw_data.get("file", "")),
            bank=self.bank,
            name=name,
            card_number=card_number,
            due_date=due_date,
            statement_total_amount_due=statement_total_amount_due,
            card_summaries=card_summaries,
            overall_total=overall_total,
            person_groups=person_groups,
            payments_refunds=credit_transactions,
            payments_refunds_total=format_amount(credit_total),
            possible_adjustment_pairs=adjustment_pairs,
            overall_reward_points=str(int(overall_reward_points)),
            reward_points_balance=reward_points_balance,
            transactions=debit_transactions,
            reconciliation=reconciliation,
        )

    def build_debug(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        pages = raw_data.get("pages", [])

        if self._last_txn_debug is not None and self._last_transactions is not None:
            txn_debug = self._last_txn_debug
            transactions = self._last_transactions
        else:
            transactions, txn_debug = _extract_bob_transactions(pages)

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
                "table_found": txn_debug.get("table_found", False),
                "detected_members": txn_debug.get("detected_members", []),
                "rejected_rows": len(txn_debug.get("rejected_rows", [])),
            },
            "card_from_filename": extract_card_from_filename(
                str(raw_data.get("file", ""))
            ),
            "txn_debug": txn_debug,
        }


class OnecardParser(BobParser):
    """Parser entrypoint for OneCard statements.

    OneCard sells the BOBCARD One card and serves its statement in the
    OneCard app. The BOB parser reads that statement. Only the bank slug
    differs, so a OneCard account keeps its own bank.
    """

    bank = "onecard"
