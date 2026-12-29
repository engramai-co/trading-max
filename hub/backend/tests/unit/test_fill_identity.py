import pytest
from trading_max.analytics.ledger import load_transactions
from trading_max.ingestion.brokers.trading212 import (
    Trading212ExportSchemaError,
    merge_export_csv_files,
    reconcile_csv_files,
)


def _fills(path, *rows):
    path.write_text(
        "Action,Time (UTC),ISIN,Ticker,Name,ID,No. of shares,Price / share,"
        "Exchange rate,Total,Currency (Total),Currency conversion fee\n"
        + "".join(
            f"Market buy,2026-01-02 09:00:00,US0000000001,AAA,{name},{identifier},2,20,1,40,GBP,0\n"
            for name, identifier in rows
        )
    )
    return path


@pytest.mark.parametrize(
    ("first", "second", "ids"),
    [
        ([("Alpha", "")], [("Alpha", "001")], ["001"]),
        ([("", "")], [("", "001")], ["001"]),
        ([("Alpha", ""), ("Alpha", "")], [("Alpha", "001")], ["", "001"]),
        ([("Alpha", "001")], [("Alpha", "002")], ["001", "002"]),
        ([("Alpha", "")], [("Beta", "")], ["", ""]),
        ([("Alpha", "001")], [("Beta", "002")], ["001", "002"]),
        ([("Alpha", "001")], [("Beta", "001")], ["001"]),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_fill_identity_across_exports(tmp_path, first, second, ids, reverse):
    paths = [_fills(tmp_path / "a.csv", *first), _fills(tmp_path / "b.csv", *second)]
    if reverse:
        paths.reverse()
    shares = 2 * len(ids)
    positions = [{"instrument": {"isin": "US0000000001"}, "quantity": str(shares)}]
    merged = merge_export_csv_files(paths, tmp_path / "merged.csv")
    for exports in (paths, [merged]):
        ledger = load_transactions(exports)
        assert ledger["Shares"].sum() == shares
        assert sorted(ledger["ID"].fillna("")) == ids
        assert reconcile_csv_files(exports, positions).status == "verified"


def test_named_fill_cannot_choose_between_two_ids(tmp_path):
    anonymous = _fills(tmp_path / "a.csv", ("Alpha", ""))
    identified = _fills(tmp_path / "b.csv", ("Alpha", "001"), ("Alpha", "002"))
    with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
        merge_export_csv_files([anonymous, identified], tmp_path / "merged.csv")


def test_fill_matches_either_name_observed_for_the_same_id(tmp_path):
    first = _fills(tmp_path / "a.csv", ("Alpha", "001"))
    renamed = _fills(tmp_path / "b.csv", ("Beta", "001"))
    anonymous = _fills(tmp_path / "c.csv", ("Alpha", ""))
    for paths in ([first, renamed, anonymous], [anonymous, renamed, first]):
        assert load_transactions(paths)["Shares"].sum() == 2


def test_renamed_round_trip_cannot_double_turnover_after_consolidation(tmp_path):
    paths = []
    for index, (name, buy, sell) in enumerate(
        [("Alpha", "001", "002"), ("Beta", "001", "002"), ("Alpha", "", "")]
    ):
        path = _fills(tmp_path / f"{index}.csv", (name, buy))
        with path.open("a") as handle:
            handle.write(
                f"Market sell,2026-01-02 10:00:00,US0000000001,AAA,{name},{sell},2,20,1,40,GBP,0\n"
            )
        paths.append(path)
    single = merge_export_csv_files(paths, tmp_path / "single.csv")
    assert reconcile_csv_files(single, []).status == "verified"
    assert load_transactions([single])["TotalN"].tolist() == [40, 40]

    previous = merge_export_csv_files(paths[:2], tmp_path / "previous.csv")
    for staged in ([previous, paths[-1]], [paths[-1], previous]):
        with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
            reconcile_csv_files(staged, [])
        with pytest.raises(Trading212ExportSchemaError, match="ambiguous"):
            merge_export_csv_files(staged, tmp_path / "staged.csv")
        with pytest.raises(ValueError, match="ambiguous"):
            load_transactions(staged)
