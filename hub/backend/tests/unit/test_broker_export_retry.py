from datetime import UTC, date, datetime

import httpx
import pytest
from trading_max.application.broker_sync import Trading212BrokerSync
from trading_max.ingestion.brokers import trading212 as broker

from hub.backend.tests.unit.test_trading212_adapter import FakeClock


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize(
    ("outcome", "error", "expected_id"),
    [
        ("Failed", broker.Trading212ExportError, 12),
        ("Canceled", broker.Trading212ExportError, 12),
        ("Processing", TimeoutError, 11),
        ("ReadTimeout", broker.Trading212Error, 11),
        ("RateLimited", broker.Trading212RateLimitError, 11),
        ("Finished", broker.Trading212ExportError, 11),
    ],
)
def test_retry_replaces_only_failed_or_canceled_exports(
    tmp_path, historical, outcome, error, expected_id
):
    store = broker.ManagedAccountStore("invest", data_root=tmp_path)
    day = date(2025, 1, 1) if historical else datetime.now(UTC).date()
    report_id = 10

    def handle(request):
        nonlocal report_id
        if request.method == "POST":
            report_id += 1
            return httpx.Response(200, json={"reportId": report_id})
        if request.url.host == "fixture.invalid":
            return httpx.Response(200, content=b"")
        if outcome == "ReadTimeout":
            raise httpx.ReadTimeout("synthetic")
        if outcome == "RateLimited":
            return httpx.Response(429)
        report = {"reportId": report_id, "status": outcome or "Finished"}
        if not outcome:
            report["downloadLink"] = "https://fixture.invalid/export"
        return httpx.Response(200, json=[report])

    def download():
        with httpx.Client(transport=httpx.MockTransport(handle)) as http:
            return Trading212BrokerSync._download_window(
                client=FakeClock().client(http),
                store=store,
                environment="live",
                start_date=day,
                end_date=day,
                historical=historical,
            )

    with pytest.raises(error):
        download()
    assert report_id == 11
    outcome = None
    path, _, downloaded_id = download()
    assert downloaded_id == report_id == expected_id
    assert path.is_file()
