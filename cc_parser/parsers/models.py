"""Pydantic models for parser input/output types."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

_NO_PAYMENT_REQUIRED = "NO PAYMENT REQUIRED"


def _check_calendar_date(value: str) -> str:
    """Reject a date string that is not a real day-first date.

    Args:
        value: A date string that matched the field pattern.

    Returns:
        The value unchanged.

    Raises:
        ValueError: If the value is not a valid ``DD/MM/YYYY`` date.
    """
    if value and value != _NO_PAYMENT_REQUIRED:
        datetime.strptime(value, "%d/%m/%Y")
    return value


# A consumer reads a date as DD/MM/YYYY. An empty string is an unknown date.
TransactionDate = Annotated[
    str,
    StringConstraints(pattern=r"^(?:\d{2}/\d{2}/\d{4})?$"),
    AfterValidator(_check_calendar_date),
]
# SBI prints NO PAYMENT REQUIRED in place of the due date on a zero-due bill.
DueDate = Annotated[
    str,
    StringConstraints(pattern=r"^(?:\d{2}/\d{2}/\d{4}|NO PAYMENT REQUIRED)$"),
    AfterValidator(_check_calendar_date),
]
# A consumer removes the commas and reads the rest as a decimal number.
AmountString = Annotated[str, StringConstraints(pattern=r"^[-+]?\d[\d,]*\.\d{2}$")]


class Transaction(BaseModel):
    """A single credit card transaction (debit or credit side)."""

    date: TransactionDate
    time: str | None = None
    narration: str
    reward_points: str | None = None
    amount: AmountString
    card_number: str | None = None
    person: str | None = None
    transaction_type: Literal["debit", "credit"] = "debit"
    credit_reasons: str | None = None
    transaction_id: str = ""
    counterparty: str | None = None


class AdjustmentPair(BaseModel):
    """A detected debit/credit pair representing a refund or reversal."""

    pair_id: str
    debit_transaction_id: str | None
    credit_transaction_id: str | None
    debit: Transaction | None
    credit: Transaction | None
    score: int
    confidence: Literal["high", "medium", "low"]
    kind: Literal[
        "exact_refund",
        "partial_refund",
        "possible_refund",
        "reversal",
        "credit_balance_refund",
    ]
    amount_delta: str
    amount_delta_percent: str | None = None
    date_gap_days: int | None = None
    merchant_similarity: float | None = None
    narration_similarity: float | None = None
    reasons: list[str] = Field(default_factory=list)


class BonusProgram(BaseModel):
    """One row from a bank's bonus/accelerated reward programs breakdown."""

    program: str
    points: str


class StatementSummary(BaseModel):
    """Account summary fields extracted from the statement header area."""

    summary_amount_candidates: list[str] = Field(default_factory=list)
    payments_credits_received: str | None = None
    previous_statement_dues: str | None = None
    purchases_debit: str | None = None
    finance_charges: str | None = None
    equation_tail: str | None = None


class Reconciliation(BaseModel):
    """Reconciliation metrics across statement/header/parsed totals.

    ``reconciled`` is the correctness signal for consumers. It is ``None``
    when the total due or the previous dues was not read, because the smart
    delta then counts the missing value as zero. It is ``True`` when both
    were read and ``smart_delta`` is under 1.00 either way, because banks
    round the total due. It is ``False`` otherwise.
    """

    statement_total_amount_due: str | None = None
    parsed_debit_total: str
    parsed_credit_total: str
    parsed_net_due_estimate: str
    header_previous_balance: str
    header_purchases_debit: str
    header_finance_charges: str
    header_payments_credits_received: str
    header_computed_due_estimate: str
    smart_expected_total: str
    smart_delta: str
    smart_credit_total: str = ""
    smart_excluded_credit_total: str = "0.00"
    prev_balance_cleared_date: str | None = None
    excess_paid_after_clearing: str | None = None
    delta_statement_vs_parsed_debit: str
    delta_statement_vs_parsed_net: str
    delta_statement_vs_header_estimate: str
    summary_amount_candidates: list[str] = Field(default_factory=list)
    reconciled: bool | None = None


class PersonGroup(BaseModel):
    """Transactions grouped by person with computed totals."""

    person: str
    transaction_count: int
    total_amount: str
    reward_points_total: str
    transactions: list[Transaction]


class CardSummary(BaseModel):
    """Aggregated totals for a person/card combination."""

    card_number: str
    person: str
    transaction_count: int
    total_amount: str
    reward_points_total: str


class ParsedStatement(BaseModel):
    """Root output of all statement parsers."""

    file: str
    bank: str
    name: str | None = None
    card_number: str | None = None
    due_date: DueDate | None = None
    statement_total_amount_due: AmountString | None = None
    card_summaries: list[CardSummary]
    overall_total: str
    person_groups: list[PersonGroup]
    payments_refunds: list[Transaction]
    payments_refunds_total: str
    overall_reward_points: str
    reward_points_balance: str | None = None
    reward_points_line_total: str | None = None
    reward_points_bonus: str | None = None
    reward_points_bonus_breakdown: list[BonusProgram] | None = None
    transactions: list[Transaction]
    reconciliation: Reconciliation
    possible_adjustment_pairs: list[AdjustmentPair] = Field(default_factory=list)


__all__ = [
    "AdjustmentPair",
    "BonusProgram",
    "CardSummary",
    "ParsedStatement",
    "PersonGroup",
    "Reconciliation",
    "StatementSummary",
    "Transaction",
]
