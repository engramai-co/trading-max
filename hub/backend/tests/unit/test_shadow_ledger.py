import csv
import io
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from itertools import permutations

import pytest
from trading_max.analytics.shadow_ledger import Posting, Statement, import_batch, replay


def statement(*rows, account="invest"):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=sorted(set().union(*rows)))
    writer.writeheader()
    writer.writerows(rows)
    return Statement(account, stream.getvalue().encode())


def row(ref, action, total, stamp="2026-10-25 01:30:00", currency="GBP", **fields):
    return {
        "ID": ref,
        "Action": action,
        "Time (UTC)": stamp,
        "Total": total,
        "Currency (Total)": currency,
        **fields,
    }


OPEN = row("start", "Opening cash", "0", "2026-01-01 00:00:00")
FUND = row("a", "Deposit", "250", "2026-03-29T01:30:00+01:00")
TRADE = {"ISIN": "TEST", "Ticker": "OLD", "No. of shares": "1.125"}


def assert_balanced(ledger):
    for entry in ledger.entries:
        balances = defaultdict(Decimal)
        for posting in entry.postings:
            assert isinstance(posting.amount, Decimal)
            balances[posting.unit] += posting.amount
        assert balances and not any(balances.values())


def test_statement_cash_fees_withholding_split_and_dst_are_auditable():
    conversion = row(
        "fx",
        "Currency conversion",
        "-100",
        "2026-03-29T02:30:00+01:00",
        **{"Converted total": "120", "Currency (Converted total)": "USD"},
    )
    buy = row(
        "buy",
        "Market buy",
        "100",
        "2026-10-25T01:30:00+01:00",
        "USD",
        **TRADE,
        **{"Currency conversion fee": "1", "Currency (Currency conversion fee)": "USD"},
    )
    dividend = row(
        "div",
        "Dividend (Dividend)",
        "8.50",
        currency="USD",
        **TRADE,
        **{"Withholding tax": "1.50", "Currency (Withholding tax)": "USD"},
    )
    opening = row("1", "Stock split open", "0", ISIN="TEST", **{"No. of shares": "2.25"})
    closing = row("2", "Stock split close", "0", **TRADE)
    original = statement(OPEN, FUND, conversion, opening, closing, dividend, buy)
    ledger = replay([original])
    assert ledger.originals == (original,)
    assert_balanced(ledger)
    snapshot = ledger.snapshots["invest"]
    assert snapshot.cash == {"GBP": Decimal("150"), "USD": Decimal("28.50")}
    assert snapshot.shares == {"isin:TEST": Decimal("2.25")}
    assert snapshot.unsourced == {}
    assert [e.event.action for e in ledger.entries if "split" in e.event.action] == [
        "stock split close",
        "stock split open",
    ]
    by_id = {e.event.reference: e for e in ledger.entries}
    assert by_id["buy"].sources[0].digest == original.digest
    assert by_id["buy"].sources[0].record == 7
    assert Posting("fee", "USD", Decimal("1")) in by_id["buy"].postings
    assert Posting("settlement", "USD", Decimal("99")) in by_id["buy"].postings
    assert Posting("withholding", "USD", Decimal("1.50")) in by_id["div"].postings
    assert Posting("dividend", "USD", Decimal("-10")) in by_id["div"].postings
    assert by_id["a"].event.occurred_at.hour == 0
    assert by_id["fx"].event.occurred_at.hour == 1
    before = replay([original], as_of=datetime(2026, 10, 25, 1, tzinfo=UTC))
    assert before.snapshots["invest"].shares == {"isin:TEST": Decimal("1.125")}
    assert before.snapshots["invest"].cash["USD"] == Decimal("20")
    with pytest.raises(ValueError, match="unbalanced"):
        replace(
            by_id["fx"],
            postings=(Posting("cash", "GBP", Decimal("-1")), Posting("cash", "USD", Decimal("1"))),
        )


def test_replay_is_invariant_to_packet_order_revision_retries_and_overlapping_transfers():
    debit = row("move", "Transfer", "-30")
    credit = row("move", "Transfer", "30")
    packets = [
        statement(OPEN, FUND, debit),
        statement(FUND, debit),
        statement({**FUND, "Revision": "2", "Total": "240"}),
        statement(OPEN, credit, account="isa"),
    ]
    expected = replay(packets)
    assert expected.snapshots["invest"].cash == {"GBP": Decimal("210")}
    assert expected.snapshots["isa"].cash == {"GBP": Decimal("30")}
    assert sum(e.event.reference == "a" for e in expected.entries) == 1
    assert sum(len(e.sources) for e in expected.entries if e.event.reference == "move") == 3
    for order in permutations(packets):
        ledger = replay([*order, *order[:2]])
        assert ledger == expected
        assert_balanced(ledger)


def test_late_fill_replays_the_anchored_history_and_restarts_from_the_last_valid_batch(tmp_path):
    initial = statement(
        {**OPEN, "Total": "120"},
        {**OPEN, "ID": "shares", "Action": "Opening shares", **TRADE},
        row("sell", "Market sell", "40", **{**TRADE, "Ticker": "NEW", "No. of shares": "2"}),
    )
    late = statement(row("buy", "Market buy", "10", "2026-02-03 13:00:00", **TRADE))
    incomplete = import_batch(tmp_path, [initial])
    assert "isin:TEST" in incomplete.snapshots["invest"].unsourced
    assert incomplete.snapshots["invest"].shares == {"isin:TEST": Decimal("-0.875")}
    with pytest.raises(ValueError, match="conflicting"):
        import_batch(tmp_path, [statement({**OPEN, "Total": "10"})])
    assert import_batch(tmp_path, []) == incomplete
    corrected = import_batch(tmp_path, [late])
    assert corrected == replay([late, initial])
    assert corrected.snapshots["invest"].cash == {"GBP": Decimal("150")}
    assert corrected.snapshots["invest"].shares == {"isin:TEST": Decimal("0.25")}
    assert corrected.snapshots["invest"].unsourced == {}
    for _ in range(10):
        assert import_batch(tmp_path, [late, initial]) == corrected


def test_overlap_preserves_anonymous_multiplicity_and_exact_decimal_text():
    anonymous = {**FUND, "ID": "", "Total": "40.000000000000000000000000001"}
    with localcontext() as ctx:
        ctx.prec = 6
        result = replay(
            [statement(OPEN, anonymous, anonymous), statement({**anonymous, "ID": "001"})]
        )
    assert result.snapshots["invest"].cash == {"GBP": Decimal("80.000000000000000000000000002")}
    assert len(result.entries) == 3


def test_opening_is_inclusive_and_simultaneous_conversion_and_transfer_remain_distinct():
    opening = {**OPEN, "Total": "100"}
    covered = row("old", "Deposit", "100", OPEN["Time (UTC)"])
    conversion = row(
        "fx",
        "Currency conversion",
        "-50",
        **{"Converted total": "60", "Currency (Converted total)": "USD"},
    )
    transfer = row("debit", "Transfer", "-20", currency="USD")
    for order in permutations((covered, conversion, transfer)):
        ledger = replay([statement(opening, *order)])
        assert_balanced(ledger)
        assert len(ledger.entries) == 3
        snapshot = ledger.snapshots["invest"]
        assert snapshot.cash == {"GBP": Decimal("50"), "USD": Decimal("40")}
        assert snapshot.unsourced == {}
        assert [p.amount for e in ledger.entries for p in e.postings if p.book == "transfer"] == [
            20
        ]


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([FUND], "opening"),
        ([OPEN, {**OPEN, "ID": "other"}], "opening"),
        ([OPEN, row("x", "Deposit", "NaN")], "amount"),
        ([OPEN, row("x", "Withdrawal", "10")], "sign"),
        ([OPEN, row("x", "Deposit", "10", "2026-01-01")], "time"),
        ([OPEN, row("x", "Deposit", "1", currency="")], "currency"),
        ([OPEN, row("x", "Market buy", "1")], "security"),
        ([OPEN, row("x", "Mystery", "1")], "action"),
        ([OPEN, row("x", "Dividend", "8", **{"Withholding tax": "2"})], "currency"),
        (
            [OPEN, row("x", "Deposit", "1", Revision="1"), row("x", "Deposit", "2", Revision="1")],
            "conflicting",
        ),
        ([OPEN, row("", "Deposit", "1", Revision="1")], "revision"),
        ([OPEN, row("x", "Currency conversion", "-10")], "conversion"),
    ],
)
def test_replay_refuses_missing_evidence_or_ambiguity(rows, message):
    with pytest.raises(ValueError, match=message):
        replay([statement(*rows)])
