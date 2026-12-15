import csv
import io
from decimal import Decimal, localcontext

import pytest
from trading_max.analytics.historical_nav import reconstruct_historical_nav
from trading_max.analytics.ledger import load_transactions
from trading_max.ingestion.brokers.trading212 import (
    REQUIRED_EXPORT_COLUMNS,
    Trading212ExportSchemaError,
    merge_export_csv_files,
    reconcile_csv_files,
)


def _cash(path, rows, *, full=False):
    values = [
        {
            "Action": "Deposit",
            "Time (UTC)": "2026-01-02 09:00:00",
            "ID": "",
            "Total": "40",
            "Currency (Total)": "GBP",
            **row,
        }
        for row in rows
    ]
    columns = set().union(*values)
    if full:
        columns.update(REQUIRED_EXPORT_COLUMNS)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sorted(columns))
        writer.writeheader()
        writer.writerows(values)
    return path


def _check_cash(tmp_path, paths, expected):
    balance = sum(expected, Decimal(0))
    assert reconcile_csv_files(paths, []).status == "verified"
    merged = merge_export_csv_files(paths, tmp_path / "merged.csv")
    for exports in [paths, [merged]]:
        rows = load_transactions(exports)
        assert sorted(Decimal(x.replace(",", "")) for x in rows["Total"]) == sorted(expected)
    result = reconstruct_historical_nav(
        export_path=merged,
        account={
            "fetched_at": "2026-01-02T12:00:00Z",
            "cash_gbp": balance,
            "total_value_gbp": balance,
            "investments_value_gbp": 0,
            "positions": [],
        },
        history_loader=lambda *_: pytest.fail("unexpected price request"),
    )
    assert result.cash_flows.verified
    (day,) = csv.DictReader(io.StringIO(result.content.decode()))
    assert (
        Decimal(day["ExternalFlowGBP"])
        == Decimal(day["SyntheticNAVGBP"])
        == balance.quantize(Decimal(".01"))
    )
    return rows


def test_ids_are_opaque_even_with_blank_cells(tmp_path):
    ids = ["001", "1", "9007199254740992", "9007199254740993", "NA", ""]
    source = _cash(tmp_path / "ids.csv", [{"ID": value} for value in ids])
    rows = _check_cash(tmp_path, [source], [Decimal("40")] * 6)
    assert set(rows["ID"].dropna()) == set(ids[:-1])


@pytest.mark.parametrize("identifier", ["", "001"])
@pytest.mark.parametrize("fee", ["Deposit fee", "Currency conversion fee"])
@pytest.mark.parametrize("reverse", [False, True])
def test_zero_fee_supplies_evidence_and_blank_does_not_erase_it(tmp_path, identifier, fee, reverse):
    paths = [
        _cash(tmp_path / "short.csv", [{"ID": identifier}]),
        _cash(tmp_path / "blank.csv", [{"ID": identifier, fee: "", "Info": ""}]),
        _cash(
            tmp_path / "full.csv",
            [
                {
                    "ID": identifier,
                    "Total": "40.00",
                    fee: "0.00",
                    f"Currency ({fee})": "GBP",
                    "Info": "Bank",
                }
            ],
            full=True,
        ),
    ]
    rows = _check_cash(tmp_path, paths[::-1] if reverse else paths, [Decimal("40.00")])
    assert rows[fee].tolist() == ["0.00"]
    assert rows["Info"].tolist() == ["Bank"]


def test_repeated_rows_retain_maximum_file_count_and_exact_amounts(tmp_path):
    first = _cash(tmp_path / "a.csv", [{"Total": "1,000.01"}, {"Total": "1000.010"}])
    second = _cash(tmp_path / "b.csv", [{"Total": "100001e-2", "ID": "001"}])
    rows = _check_cash(tmp_path, [first, second], [Decimal("1000.01"), Decimal("1000.01")])
    assert rows["ID"].dropna().tolist() == ["001"]


def test_decimal_evidence_does_not_round_at_context_precision(tmp_path):
    amounts = ["40.000000000000000000000000001", "40.000000000000000000000000002"]
    paths = [_cash(tmp_path / f"{i}.csv", [{"Total": amount}]) for i, amount in enumerate(amounts)]
    with localcontext() as ctx:
        ctx.prec = 6
        merged = merge_export_csv_files(paths, tmp_path / "merged.csv")
        assert sorted(load_transactions([merged])["Total"]) == amounts
    _check_cash(tmp_path, paths, list(map(Decimal, amounts)))


def test_ambiguous_idless_overlap_never_replaces_ledger(tmp_path):
    paths = [
        _cash(tmp_path / "short.csv", [{}]),
        _cash(tmp_path / "full.csv", [{"ID": "001"}, {"ID": "1"}]),
    ]
    destination = tmp_path / "merged.csv"
    destination.write_text("old")
    for order in [paths, paths[::-1]]:
        with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
            merge_export_csv_files(order, destination)
        with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
            reconcile_csv_files(order, [])
        with pytest.raises(ValueError, match="ambiguous"):
            load_transactions(order)
    assert destination.read_text() == "old"


def test_zero_fee_cannot_match_known_nonzero_fee(tmp_path):
    paths = [
        _cash(tmp_path / f"{fee}.csv", [{"Deposit fee": fee, "Currency (Deposit fee)": "GBP"}])
        for fee in ("0", "1")
    ]
    _check_cash(tmp_path, paths, [Decimal("40"), Decimal("40")])
    for path, fee in zip(paths, ("0", "1"), strict=True):
        _cash(path, [{"ID": "001", "Deposit fee": fee, "Currency (Deposit fee)": "GBP"}])
    with pytest.raises(Trading212ExportSchemaError, match="conflicting"):
        merge_export_csv_files(paths, tmp_path / "merged.csv")


def test_an_identified_summary_cannot_choose_between_different_details(tmp_path):
    summary = _cash(tmp_path / "summary.csv", [{"ID": "001"}])
    details = _cash(tmp_path / "details.csv", [{"Info": "Bank"}, {"Info": "Card"}])
    with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
        merge_export_csv_files([summary, details], tmp_path / "merged.csv")


def test_identical_anonymous_fills_reconcile_by_file_count(tmp_path):
    buy = {
        "Action": "Market buy",
        "Ticker": "AAA",
        "ISIN": "US0000000001",
        "No. of shares": "2",
        "Price / share": "20",
    }
    first = _cash(tmp_path / "a.csv", [buy, buy], full=True)
    second = _cash(tmp_path / "b.csv", [{**buy, "No. of shares": "2.0"}], full=True)
    positions = [{"instrument": {"isin": "US0000000001"}, "quantity": "4"}]
    merged = merge_export_csv_files([first, second], tmp_path / "merged.csv")
    for paths in ([first, second], [merged]):
        assert reconcile_csv_files(paths, positions).status == "verified"
        assert load_transactions(paths)["Shares"].sum() == Decimal("4")
