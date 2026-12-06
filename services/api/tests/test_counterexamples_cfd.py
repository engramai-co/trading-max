"""Counterexamples and anti-mutant controls for AUD-3.10 and CFD short positions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from services.api.tests.counterexample_harness import (
    CFD_COLUMNS,
    KnownDefectFailure,
    api_client,
    cfd_tx_csv,
    close_decimal,
    expect_defect,
    format_csv,
    run_job_via_sqlite,
    seed_baseline_invest_and_isa_for_cfd,
)
from services.api.tests.independent_money_ledger import CfdLedgerExpectation, replay_cfd_csvs

_ROW_REF_RE = re.compile(r"\b(?:rows?|lines?)\b[^\d\n]{0,16}\d+")
_CSV_NAME_RE = re.compile(r"\b[\w.-]+\.csv\b")
_ROW_AMBIGUITY_RE = re.compile(
    r"\b(?:duplicates?|ambiguous|ambiguity|indistinguishable|identical|twins?)\b"
)
_ROW_OBJECT_RE = re.compile(r"\b(?:rows?|lines?|events?|transactions?|records?)\b")
_FILENAME_DISQUALIFIERS = ("filename", "file name", "already exists")


def _has_row_and_ambiguity_cause(text: str) -> bool:
    low = text.lower()
    if any(tok in low for tok in _FILENAME_DISQUALIFIERS):
        return False
    stripped = _CSV_NAME_RE.sub(" ", low)
    has_row_ref = _ROW_REF_RE.search(stripped) is not None
    has_ambiguity = _ROW_AMBIGUITY_RE.search(stripped) is not None or (
        "conflict" in stripped and _ROW_OBJECT_RE.search(stripped) is not None
    )
    return has_row_ref and has_ambiguity


def _is_same_file_twin_rejection(detail: Mapping[str, Any], *, filename: str) -> bool:
    code = str(detail.get("code") or "").lower()
    msg = str(detail.get("message") or "").lower()
    if any(tok in code for tok in _FILENAME_DISQUALIFIERS):
        return False
    if any(tok in msg for tok in _FILENAME_DISQUALIFIERS):
        return False

    code_row = any(tok in code for tok in ("row", "twin", "idless", "id_less"))
    code_ambiguity = any(
        tok in code for tok in ("ambiguous", "twin", "indistinguishable", "duplicate")
    )
    code_same_file = any(tok in code for tok in ("same_file", "same_export", "within_file"))
    same_file_msg = (
        filename.lower() in msg or "same file" in msg or "same-file" in msg or "within" in msg
    )

    if code != "cfd_import_invalid" and code_row and code_ambiguity:
        if code_same_file or "twin" in code:
            return True
        return same_file_msg and _ROW_REF_RE.search(msg) is not None

    return _has_row_and_ambiguity_cause(msg) and same_file_msg


def _twin_row_acceptance_satisfied(
    status: Mapping[str, Any],
    dash_cfd: Mapping[str, Any],
    *,
    expected: CfdLedgerExpectation,
    filename: str,
) -> bool:
    counted_both = (
        status.get("uniqueEvents") == expected.unique_events == 2
        and close_decimal(dash_cfd.get("endingValueGbp"), expected.realised_cash_equity_proxy_gbp)
        and close_decimal(dash_cfd.get("netExternalFlowsGbp"), expected.household_external_flow_gbp)
    )
    if counted_both:
        return True

    twins_file_warnings = [
        str(warning)
        for file_entry in status.get("files", [])
        if file_entry.get("filename") == filename
        for warning in file_entry.get("warnings", [])
    ]
    global_warnings = [str(warning) for warning in status.get("warnings", [])]
    file_acknowledged = any(_has_row_and_ambiguity_cause(w) for w in twins_file_warnings)
    global_acknowledged = any(
        _has_row_and_ambiguity_cause(w)
        and (filename.lower() in w.lower() or "same file" in w.lower() or "same-file" in w.lower())
        for w in global_warnings
    )
    return bool(
        status.get("totalRawRows") == 2
        and (file_acknowledged or global_acknowledged)
        and (
            (
                status.get("uniqueEvents") == 2
                and close_decimal(dash_cfd.get("endingValueGbp"), Decimal("100.00"))
            )
            or (
                status.get("uniqueEvents") == 1
                and status.get("duplicateEvents") == 1
                and close_decimal(dash_cfd.get("endingValueGbp"), Decimal("50.00"))
            )
        )
    )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-3.10: CFD re-import of ID-less row with reformatted decimal (10 vs 10.00) "
        "double-counts cash flow"
    ),
)
def test_cfd_idless_reimport_reformatted_decimal_no_double_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    csv_1 = cfd_tx_csv([("", "Deposit", "10", "2026-01-02T00:00:00Z")])
    csv_2 = cfd_tx_csv([("", "Deposit", "10.00", "2026-01-02T00:00:00Z")])
    expected = replay_cfd_csvs([csv_1, csv_2])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            for name, payload in (("export-a.csv", csv_1), ("export-b.csv", csv_2)):
                resp = api.post(
                    "/v1/imports/trading212/cfd",
                    content=payload.encode("utf-8"),
                    headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": name},
                )
                assert resp.status_code == 200, resp.text
        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        status_resp = api.get("/v1/imports/trading212/cfd")
        assert status_resp.status_code == 200, status_resp.text
        status = status_resp.json()

        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()

        hist_resp = api.get("/v1/dashboard/history?range=ALL&scope=cfd")
        assert hist_resp.status_code == 200, hist_resp.text
        hist = hist_resp.json()
        assert hist["nav"], "expected CFD history points"
        assert "cfd" in hist["nav"][-1], hist["nav"][-1]

    with expect_defect("AUD-3.10"):
        assert status["uniqueEvents"] == expected.unique_events
        assert close_decimal(dash["cfd"]["endingValueGbp"], expected.realised_cash_equity_proxy_gbp)
        assert close_decimal(
            dash["cfd"]["netExternalFlowsGbp"], expected.household_external_flow_gbp
        )
        assert close_decimal(hist["nav"][-1]["cfd"], expected.realised_cash_equity_proxy_gbp)
        assert close_decimal(
            hist["nav"][-1]["cfdNetContributionsGbp"], expected.account_cash_flow_gbp
        )


@pytest.mark.xfail(
    strict=True,
    raises=KnownDefectFailure,
    reason=(
        "AUD-3.10: indistinguishable ID-less rows in the same CFD file are silently merged "
        "without warning"
    ),
)
def test_cfd_idless_same_file_twin_rows_not_silently_merged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    twins_csv = cfd_tx_csv(
        [
            ("", "Deposit", "50.00", "2026-01-02T10:00:00Z"),
            ("", "Deposit", "50.00", "2026-01-02T10:00:00Z"),
        ]
    )
    single_row_control = cfd_tx_csv([("", "Deposit", "25.00", "2026-01-03T10:00:00Z")])
    expected = replay_cfd_csvs([twins_csv])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            resp = api.post(
                "/v1/imports/trading212/cfd",
                content=twins_csv.encode("utf-8"),
                headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": "twins.csv"},
            )
            assert resp.status_code in {200, 422}, resp.text
            if resp.status_code == 422:
                detail = resp.json().get("detail")
                assert isinstance(detail, dict), detail
                status_after_reject = api.get("/v1/imports/trading212/cfd")
                assert status_after_reject.status_code == 200
                # Confirm a valid file even with the same filename still passes
                # so filename-conflict or blanket 422 rejections cannot pose as a fix.
                control_resp = api.post(
                    "/v1/imports/trading212/cfd",
                    content=single_row_control.encode("utf-8"),
                    headers={
                        **auth,
                        "Content-Type": "text/csv",
                        "X-Trading-Max-Filename": "twins.csv",
                    },
                )
                assert control_resp.status_code == 200, control_resp.text
                with expect_defect("AUD-3.10"):
                    assert _is_same_file_twin_rejection(detail, filename="twins.csv"), detail
                    assert status_after_reject.json()["importedFiles"] == 0
                    assert status_after_reject.json()["uniqueEvents"] == 0
                return

        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        status_resp = api.get("/v1/imports/trading212/cfd")
        assert status_resp.status_code == 200, status_resp.text
        status = status_resp.json()
        dash_resp = api.get("/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.text
        dash = dash_resp.json()

    with expect_defect("AUD-3.10"):
        assert _twin_row_acceptance_satisfied(
            status, dash["cfd"], expected=expected, filename="twins.csv"
        ), (
            f"silent merge of twin rows without count or row-level ambiguity flag: status={status}, cfd={dash['cfd']}"
        )


def test_cfd_unrelated_warning_does_not_satisfy_twin_row_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: unrelated row/filename warnings cannot mask merged £50 twin rows."""
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    twins_csv = cfd_tx_csv(
        [
            ("", "Deposit", "50.00", "2026-01-02T10:00:00Z"),
            ("", "Deposit", "50.00", "2026-01-02T10:00:00Z"),
        ]
    )
    expected = replay_cfd_csvs([twins_csv])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            resp = api.post(
                "/v1/imports/trading212/cfd",
                content=twins_csv.encode("utf-8"),
                headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": "twins.csv"},
            )
            assert resp.status_code == 200, resp.text
        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        status = api.get("/v1/imports/trading212/cfd").json()
        dash_cfd = api.get("/v1/dashboard").json()["cfd"]

    decoy_status = {
        **status,
        "warnings": [
            "row timestamps are UTC",
            "duplicate CFD export content supplied: twins.csv",
            "twins.csv row 2 has informational note",
        ],
        "files": [
            {
                **file_entry,
                "warnings": [
                    "row timestamps are UTC",
                    "row 2 parsed successfully",
                ],
            }
            for file_entry in status.get("files", [])
        ],
    }
    assert not _twin_row_acceptance_satisfied(
        decoy_status, dash_cfd, expected=expected, filename="twins.csv"
    )
    assert not _is_same_file_twin_rejection(
        {"code": "cfd_import_invalid", "message": "twins.csv row 2 is missing Amount"},
        filename="twins.csv",
    )
    assert not _is_same_file_twin_rejection(
        {"code": "cfd_import_invalid", "message": "row timestamps are UTC"},
        filename="twins.csv",
    )
    assert not _is_same_file_twin_rejection(
        {"code": "filename_conflict", "message": "twins.csv already exists"},
        filename="twins.csv",
    )
    assert not _is_same_file_twin_rejection(
        {"code": "cfd_import_invalid", "message": "twins.csv row 2 filename conflict"},
        filename="twins.csv",
    )
    assert not _is_same_file_twin_rejection(
        {"code": "cfd_duplicate_filename", "message": "twins.csv rows 2 and 3 already exists"},
        filename="twins.csv",
    )
    assert _is_same_file_twin_rejection(
        {
            "code": "cfd_import_invalid",
            "message": "twins.csv rows 2 and 3 are indistinguishable duplicate ID-less rows",
        },
        filename="twins.csv",
    )
    assert _is_same_file_twin_rejection(
        {
            "code": "cfd_same_file_twin_rows",
            "message": "twins.csv rows 2 and 3 cannot be distinguished",
        },
        filename="twins.csv",
    )


def test_cfd_idless_different_amounts_same_timestamp_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control test killing any mutant that drops amount from CFD unkeyed identity."""
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    diff_csv = cfd_tx_csv(
        [
            ("", "Deposit", "10.00", "2026-01-02T00:00:00Z"),
            ("", "Deposit", "25.00", "2026-01-02T00:00:00Z"),
        ]
    )
    expected = replay_cfd_csvs([diff_csv])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            resp = api.post(
                "/v1/imports/trading212/cfd",
                content=diff_csv.encode("utf-8"),
                headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": "diff.csv"},
            )
            assert resp.status_code == 200, resp.text
        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        status = api.get("/v1/imports/trading212/cfd").json()
        assert status["uniqueEvents"] == expected.unique_events
        dash = api.get("/v1/dashboard").json()
        assert close_decimal(dash["cfd"]["endingValueGbp"], expected.realised_cash_equity_proxy_gbp)
        assert close_decimal(
            dash["cfd"]["netExternalFlowsGbp"], expected.household_external_flow_gbp
        )


def test_cfd_distinct_ids_same_amount_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    csv_a = cfd_tx_csv([("dep-1", "Deposit", "10", "2026-01-02T00:00:00Z")])
    csv_b = cfd_tx_csv([("dep-2", "Deposit", "10.00", "2026-01-02T00:00:00Z")])
    expected = replay_cfd_csvs([csv_a, csv_b])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            for name, payload in (("id1.csv", csv_a), ("id2.csv", csv_b)):
                resp = api.post(
                    "/v1/imports/trading212/cfd",
                    content=payload.encode("utf-8"),
                    headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": name},
                )
                assert resp.status_code == 200, resp.text
        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        status = api.get("/v1/imports/trading212/cfd").json()
        assert status["uniqueEvents"] == expected.unique_events
        dash = api.get("/v1/dashboard").json()
        assert close_decimal(dash["cfd"]["endingValueGbp"], expected.realised_cash_equity_proxy_gbp)


def test_cfd_short_position_publishes_realised_pnl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control ensuring legitimate CFD short positions remain valid across AUD-4.3."""
    _store, manager = seed_baseline_invest_and_isa_for_cfd(tmp_path, monkeypatch)
    cfd_csv = format_csv(
        CFD_COLUMNS,
        [
            {
                "Record Type": "Transaction",
                "Date (UTC)": "2026-01-02T09:00:00Z",
                "Account currency": "GBP",
                "Transaction ID": "cfd-dep-1",
                "Transaction type": "Deposit",
                "Amount (account currency)": "100.00",
            },
            {
                "Record Type": "Closed position",
                "Date (UTC)": "2026-01-03T12:00:00Z",
                "Date opened (UTC)": "2026-01-02T10:00:00Z",
                "Date closed (UTC)": "2026-01-03T12:00:00Z",
                "Account currency": "GBP",
                "Instrument": "Alpha Corp",
                "Symbol": "AAA",
                "Instrument currency": "GBP",
                "Direction": "Sell",
                "Units": "2",
                "Position ID": "short-pos-1",
                "Order ID": "short-ord-1",
                "Average price (instrument currency)": "50.00",
                "Exchange rate": "1",
                "Result (account currency)": "25.00",
                "FX fee (account currency)": "-1.00",
                "Result after FX fee (account currency)": "24.00",
                "Overnight interest (account currency)": "-2.00",
                "Dividend adjustment (account currency)": "0.00",
                "Total result (account currency)": "22.00",
            },
        ],
    )
    expected = replay_cfd_csvs([cfd_csv])
    auth = {"Authorization": "Bearer synthetic-secret"}

    try:
        with api_client(tmp_path) as api:
            resp = api.post(
                "/v1/imports/trading212/cfd",
                content=cfd_csv.encode("utf-8"),
                headers={**auth, "Content-Type": "text/csv", "X-Trading-Max-Filename": "short.csv"},
            )
            assert resp.status_code == 200, resp.text
        completed = run_job_via_sqlite(manager, scope="cfd", skip_sync=True)
        assert completed.status.value == "succeeded", completed.error
    finally:
        manager.close()

    with api_client(tmp_path) as api:
        dash = api.get("/v1/dashboard").json()
        assert close_decimal(dash["cfd"]["endingValueGbp"], expected.realised_cash_equity_proxy_gbp)
        assert close_decimal(dash["cfd"]["netRealisedPnlGbp"], expected.net_realised_pnl_gbp)
