"""BOB statement rows keep the raw narration and name the payee apart."""

from cc_parser.parsers.bob import _extract_bob_transactions


def test_counterparty_drops_rail_prefix_and_country_code() -> None:
    table = [
        ["TRANSACTION DETAILS", None, None, None, None, None, None],
        [
            "01/01/2099\n02/01/2099\n03/01/2099",
            None,
            (
                "CUSTOMER (PRIMARY CARD - 0000)\nUPI-SAMPLE STORE\n"
                "SAMPLESTORE 356\nBILLDESK PAYMENT-MOBILE APP"
            ),
            "1\n2",
            None,
            None,
            "100.00 DR\n200.00 DR\n300.00 CR",
        ],
    ]

    transactions, _ = _extract_bob_transactions([{"tables": [table]}])

    assert [(t.narration, t.counterparty) for t in transactions] == [
        ("UPI-SAMPLE STORE", "SAMPLE STORE"),
        ("SAMPLESTORE 356", "SAMPLESTORE"),
        ("BILLDESK PAYMENT-MOBILE APP", "BILLDESK PAYMENT-MOBILE APP"),
    ]
