from datetime import UTC, datetime

import pytest

from tools import ci_preview
from tools.build_broker_preview import create_broker_inputs, prepare_destination
from tools.serve_broker_preview import is_preview


def test_ci_preview_cannot_mix_with_broker_or_user_state(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    (root / ci_preview.VERSION).touch()
    assert is_preview(root)
    with pytest.raises(ValueError, match="synthetic"):
        prepare_destination(root)
    (root / "BROKER_MOCK_ONLY").touch()
    assert not is_preview(root)
    with pytest.raises(ValueError, match="empty"):
        ci_preview.build(root)


def test_synthetic_broker_costs_and_research_inputs(tmp_path, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=UTC):
            return ci_preview.AS_OF.astimezone(tz)

    monkeypatch.setattr(ci_preview.build_broker_preview, "datetime", Frozen)
    monkeypatch.setattr("tools.extend_broker_preview.datetime", Frozen)
    tickers, markets = create_broker_inputs(tmp_path, ci_preview.FIXTURE, synthetic=ci_preview)
    assert {"AAPL", "BE", "GOOGL", "NVDA", "EQQQ.L"} <= set(tickers)
    assert markets["GBPUSD=X"]["quote"] == 1.25
    assert markets["NVDA"]["quote"] == markets["NVDA"]["daily"]["2026-11-10"]
    assert sum(row.weight_pct for row in ci_preview.ReferenceData().fetch("EQQQ.L").holdings) == 100
    assert "2026-09-30" in ci_preview.financials("NVDA")["quarterlyIncomeStatement"][0]
