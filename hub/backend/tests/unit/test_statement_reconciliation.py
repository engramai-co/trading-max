import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import chain
from zoneinfo import ZoneInfo

import pytest
from trading_max.analytics.accounts import latest_snapshot_path, metrics_from_snapshot_file
from trading_max.analytics.shadow_ledger import Statement, import_batch
from trading_max.analytics.statement_reconciliation import (
    AccountClose,
    Balance,
    Marks,
    compare_days,
    compare_months,
)
from trading_max.ingestion.brokers.trading212 import ManagedAccountStore

from hub.backend.tests.unit.test_trading212_adapter import _snapshot_payload

JAN = datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC)
FEB = datetime(2026, 2, 28, 23, 59, 59, tzinfo=UTC)
HEADER = b"Action,Time (UTC),Total,Currency (Total),ID,ISIN,No. of shares,Converted total,Currency (Converted total)\n"
INVEST = Statement(
    "invest",
    HEADER + b"Opening cash,2026-01-01 00:00:00,300,GBP,open,,,,\n"
    b"Market buy,2026-01-12 12:00:00,100,GBP,buy,A,1.25,,\n"
    b"Currency conversion,2026-01-30 13:00:00,-50,GBP,fx,,,60,USD\n"
    b"Market sell,2026-02-01 00:00:00,25,GBP,sell,A,0.25,,\n"
    b"Transfer,2026-02-28 23:59:59,-25,GBP,move,,,,\n"
    b"Deposit,2026-03-01 00:00:00,1000,GBP,next,,,,\n",
)
ISA = Statement(
    "isa",
    HEADER + b"Opening cash,2026-01-01 00:00:00,50,GBP,open,,,,\n"
    b"Opening shares,2026-01-01 00:00:00,0,,shares,B,2,,\n"
    b"Stock split close,2026-02-05 10:00:00,0,,close,B,2,,\n"
    b"Stock split open,2026-02-05 10:00:00,0,,split,B,4,,\n"
    b"Transfer,2026-02-28 23:59:59,25,GBP,move,,,,\n",
)
CLOSES = (
    AccountClose(
        "invest",
        JAN,
        "invest-jan",
        {
            "GBP": Balance(Decimal("150"), Decimal("150")),
            "USD": Balance(Decimal("60"), Decimal("48")),
        },
        {"isin:A": Balance(Decimal("1.25"), Decimal("112.50"))},
        Decimal("310.50"),
    ),
    AccountClose(
        "isa",
        JAN,
        "isa-jan",
        {"GBP": Balance(Decimal("50"), Decimal("50"))},
        {"isin:B": Balance(Decimal("2"), Decimal("100"))},
        Decimal("150"),
    ),
    AccountClose(
        "invest",
        FEB,
        "invest-feb",
        {
            "GBP": Balance(Decimal("150"), Decimal("150")),
            "USD": Balance(Decimal("60"), Decimal("45")),
        },
        {"isin:A": Balance(Decimal("1"), Decimal("98"), Decimal("98"))},
        Decimal("293"),
    ),
    AccountClose(
        "isa",
        FEB,
        "isa-feb",
        {"GBP": Balance(Decimal("75"), Decimal("75"))},
        {"isin:B": Balance(Decimal("4"), Decimal("108"))},
        Decimal("183"),
    ),
)
MARKS = {
    JAN: Marks(
        "jan-prices", {"USD": Decimal("0.80"), "isin:A": Decimal("90"), "isin:B": Decimal("50")}
    ),
    FEB: Marks(
        "feb-prices", {"USD": Decimal("0.75"), "isin:A": Decimal("99"), "isin:B": Decimal("27")}
    ),
}


def test_two_closes_check_native_balances_and_explain_only_the_price_residual():
    reports = compare_months([INVEST, ISA], reversed(CLOSES), MARKS)
    assert [report.close for report in reports] == list(CLOSES)
    assert [report.rows[-1].actual for report in reports] == [
        Decimal("310.50"),
        Decimal("150"),
        Decimal("294"),
        Decimal("183"),
    ]
    rows = list(chain.from_iterable(report.rows for report in reports))
    assert len(rows) == 24
    assert [(r.kind, r.unit, r.delta) for r in rows if r.status != "matched"] == [
        ("value_gbp", "isin:A", Decimal("1")),
        ("total_gbp", "GBP", Decimal("1")),
    ]
    assert all(row.status == "explained" and row.evidence for row in rows if row.delta)
    assert reports[2].marks.source == "feb-prices"


def test_offsetting_gaps_and_missing_units_cannot_pass_via_the_total():
    altered = replace(
        CLOSES[0],
        cash={
            "GBP": Balance(Decimal("149"), Decimal("149")),
            "USD": Balance(Decimal("60"), Decimal("49")),
        },
        shares={"isin:OTHER": Balance(Decimal("1.25"), Decimal("112.50"))},
    )
    first, *_ = compare_months([ISA, INVEST], [altered, *CLOSES[1:]], MARKS)
    assert first.rows[-1].status == "matched"
    problems = {(r.kind, r.unit): r.delta for r in first.rows if r.status == "mismatch"}
    assert problems["cash", "GBP"] == 1
    assert problems["shares", "isin:OTHER"] == Decimal("-1.25")
    assert problems["shares", "isin:A"] == Decimal("1.25")
    assert problems["value_gbp", "USD"] == -1


@pytest.mark.parametrize("rate", [None, Decimal("97")])
def test_unsubstantiated_valuation_residual_never_becomes_explained(rate):
    bad = replace(CLOSES[2], shares={"isin:A": Balance(Decimal("1"), Decimal("98"), rate)})
    reports = compare_months([INVEST, ISA], [*CLOSES[:2], bad, CLOSES[3]], MARKS)
    assert [r.status for r in reports[2].rows if r.delta] == ["mismatch", "mismatch"]


def test_statement_total_disagreement_is_separate_from_the_known_price_gap():
    bad = replace(CLOSES[2], total_gbp=Decimal("293.01"))
    reports = compare_months([INVEST, ISA], [*CLOSES[:2], bad, CLOSES[3]], MARKS)
    assert [(r.kind, r.delta, r.status) for r in reports[2].rows if r.delta] == [
        ("value_gbp", Decimal("1"), "explained"),
        ("statement_sum_gbp", Decimal("-0.01"), "mismatch"),
        ("total_gbp", Decimal("0.99"), "mismatch"),
    ]


def test_matching_ending_cash_keeps_the_first_unsourced_debit_visible():
    extra = Statement(
        "isa",
        HEADER + b"Withdrawal,2026-01-10 12:00:00,-60,GBP,debit,,,,\n"
        b"Deposit,2026-01-11 12:00:00,60,GBP,credit,,,,\n",
    )
    reports = compare_months([INVEST, ISA, extra], CLOSES, MARKS)
    issue = reports[1].rows[0]
    assert (issue.unit, issue.status, issue.delta) == ("GBP", "unsourced", 0)
    assert issue.evidence.digest == extra.digest


@pytest.mark.parametrize(
    "closes",
    [
        CLOSES[:-1],
        [*CLOSES, CLOSES[-1]],
        [*CLOSES[:2], *(replace(c, cutoff=FEB.replace(month=4)) for c in CLOSES[2:])],
    ],
)
def test_requires_one_statement_per_account_for_adjacent_months(closes):
    with pytest.raises(ValueError, match=r"cutoff|statement"):
        compare_months([INVEST, ISA], closes, MARKS)


SEPTEMBER = datetime(2027, 9, 30, 23, tzinfo=UTC)
EARLY = datetime(2027, 10, 31, 1, 30, tzinfo=ZoneInfo("Europe/London"))
LATE = EARLY.replace(fold=1)
OPENING = HEADER + b"Opening cash,2027-09-01 00:00:00,100,GBP,open,,,,\n"
ACCOUNTS = (
    Statement("invest", OPENING),
    Statement("isa", OPENING + b"Deposit,2027-10-31 01:00:00,25,GBP,move,,,,\n"),
)


def _cash_close(account, cutoff):
    amount = Decimal("100")
    return AccountClose(
        account, cutoff, f"{account}-{cutoff.month}", {"GBP": Balance(amount, amount)}, {}, amount
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_two_folds_of_the_same_wall_time_cannot_share_account_coverage(reverse):
    closes = [
        _cash_close("invest", SEPTEMBER),
        _cash_close("isa", SEPTEMBER),
        _cash_close("invest", EARLY),
        _cash_close("isa", LATE),
    ]
    marks = {SEPTEMBER: Marks("sep", {}), EARLY: Marks("oct", {})}
    with pytest.raises(ValueError, match="cutoff"):
        compare_months(ACCOUNTS, closes[::-1] if reverse else closes, marks)


@pytest.mark.parametrize(("instant", "expected"), [(EARLY, 100), (LATE, 125)])
def test_equivalent_utc_and_london_cutoffs_use_the_correct_side_of_the_deposit(instant, expected):
    utc = instant.astimezone(UTC)
    closes = [
        _cash_close("invest", SEPTEMBER),
        _cash_close("isa", SEPTEMBER),
        _cash_close("invest", instant),
        _cash_close("isa", utc),
    ]
    marks = {SEPTEMBER: Marks("sep", {}), utc: Marks("oct", {})}
    last = compare_months(ACCOUNTS, closes, marks)[-1]
    assert last.rows[-1].actual == expected
    assert last.rows[-1].delta == expected - 100


def test_marks_from_the_other_fold_do_not_cover_this_cutoff():
    first = _cash_close("invest", SEPTEMBER)
    second = _cash_close("invest", EARLY)
    marks = {SEPTEMBER: Marks("sep", {}), LATE: Marks("oct", {})}
    with pytest.raises(ValueError, match="mark"):
        compare_months(ACCOUNTS[:1], [first, second], marks)


def test_unchanged_balances_still_require_independent_statement_sources():
    first = _cash_close("invest", SEPTEMBER)
    second = _cash_close("invest", EARLY)
    marks = {SEPTEMBER: Marks("sep", {}), EARLY: Marks("oct", {})}
    with pytest.raises(ValueError, match="source"):
        compare_months(ACCOUNTS[:1], [first, replace(second, source=first.source)], marks)
    assert len(compare_months(ACCOUNTS[:1], [first, second], marks)) == 2


def test_each_account_requires_adjacent_months_in_its_own_statement_dates():
    closes = list(CLOSES)
    closes[1] = replace(closes[1], cutoff=datetime.fromisoformat("2026-02-01T00:59:59+01:00"))
    with pytest.raises(ValueError, match="adjacent"):
        compare_months([INVEST, ISA], closes, MARKS)
    closes[3] = replace(closes[3], cutoff=datetime.fromisoformat("2026-03-01T00:59:59+01:00"))
    assert len(compare_months([INVEST, ISA], closes, MARKS)) == 4


def test_missing_or_invalid_quotes_are_never_zero_or_forward_filled():
    with pytest.raises(ValueError, match="mark"):
        compare_months([INVEST, ISA], CLOSES, {JAN: MARKS[JAN]})
    for price in (Decimal("0"), Decimal("NaN"), 0.75):
        wrong = Marks("feb-prices", {**MARKS[FEB].gbp_per_unit, "USD": price})
        with pytest.raises(ValueError, match="mark"):
            compare_months([INVEST, ISA], CLOSES, {**MARKS, FEB: wrong})


def test_recover_in_isolation_then_read_unchanged_legacy_balances(tmp_path):
    legacy = tmp_path / "legacy"
    for account in ("invest", "isa"):
        payload = _snapshot_payload()
        payload["environment"] = "demo"
        if account == "isa":
            payload["account_summary"]["cash"]["availableToTrade"] = "20"
            payload["account_summary"]["totalValue"] = "120"
        ManagedAccountStore(account, data_root=legacy).write_snapshot(payload)

    def read_legacy():
        result = {}
        for account in ("invest", "isa"):
            path = latest_snapshot_path(account, data_root=legacy)
            result[account] = (path.read_bytes(), metrics_from_snapshot_file(account, path))
        return result

    before = read_legacy()
    candidate = tmp_path / "shadow"
    loaded = import_batch(candidate, [INVEST, ISA])
    reports = compare_months(loaded.originals, CLOSES, MARKS)
    restored = shutil.copytree(candidate, tmp_path / "isolated")
    candidate.rename(tmp_path / "retired")
    rebuilt = import_batch(restored, [])
    assert compare_months(rebuilt.originals, CLOSES, MARKS) == reports
    assert [report.rows[-1].actual for report in reports[-2:]] == [294, 183]
    restored.rename(tmp_path / "offline")
    after = read_legacy()
    assert after == before
    assert [metrics.total_value_gbp for _, metrics in after.values()] == [110, 120]


def _daily_balances(days=14):
    observations = []
    marks = {}
    for offset in range(days):
        cutoff = JAN + timedelta(days=offset)
        split = cutoff.day >= 5 and cutoff.month == 2
        marks[cutoff] = Marks(
            f"marks-{offset}",
            {
                "USD": Decimal("0.80"),
                "isin:A": Decimal("90"),
                "isin:B": Decimal(25 if split else 50),
            },
        )
        invest, isa = CLOSES[:2]
        if offset:
            invest = replace(
                invest,
                cash={**invest.cash, "GBP": Balance(Decimal(175), Decimal(175))},
                shares={"isin:A": Balance(Decimal(1), Decimal(90))},
                total_gbp=Decimal(313),
            )
        if split:
            isa = replace(isa, shares={"isin:B": Balance(Decimal(4), Decimal(100))})
        for close in (invest, isa):
            observations.append(replace(close, cutoff=cutoff, source=f"{close.account}-{offset}"))
    return observations, marks


def test_fourteen_daily_checks_cover_the_sale_split_and_weekends():
    observations, marks = _daily_balances()
    reports = compare_days([INVEST, ISA], reversed(observations), marks)
    assert [report.close for report in reports] == observations
    assert len(reports) == 28
    assert all(row.status == "matched" for report in reports for row in report.rows)

    observations[11] = replace(observations[11], shares=CLOSES[1].shares)
    reports = compare_days([INVEST, ISA], observations, marks)
    assert [
        (r.close.cutoff.day, row.unit, row.delta)
        for r in reports
        for row in r.rows
        if row.status != "matched"
    ] == [(5, "isin:B", 2)]


def test_parallel_window_requires_every_day_and_every_account():
    observations, marks = _daily_balances(15)
    with pytest.raises(ValueError, match="coverage"):
        compare_days([INVEST, ISA], observations[1:], marks)
    for incomplete in (observations[:26], observations[:4] + observations[6:]):
        with pytest.raises(ValueError, match="consecutive"):
            compare_days([INVEST, ISA], incomplete, marks)


def test_fourteen_utc_dates_may_repeat_a_london_day():
    start = datetime(2027, 10, 18, 23, 30, tzinfo=UTC)
    cutoffs = [start + timedelta(days=i) for i in range(14)]
    closes = [
        replace(_cash_close("invest", cutoff), source=cutoff.isoformat()) for cutoff in cutoffs
    ]
    marks = {cutoff: Marks("prices", {}) for cutoff in cutoffs}
    with pytest.raises(ValueError, match="consecutive"):
        compare_days(ACCOUNTS[:1], closes, marks)
    later = cutoffs[-1] + timedelta(hours=1)
    closes[-1] = _cash_close("invest", later)
    marks[later] = marks.pop(cutoffs[-1])
    assert len(compare_days(ACCOUNTS[:1], closes, marks)) == 14
