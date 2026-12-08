"""CI gate tests for MX-15 paired MaxAI-Bench evaluation (offline fake model, repeat >= 3)."""

from __future__ import annotations

import asyncio
import json

import pytest

from tools import evaluate_assistant
from tools.assistant_eval_paired import (
    MX15_PAIRED_ITEMS,
    MX15_PAIRED_SHA256,
    audit_mx15_paired_dataset,
    mx15_paired_digest,
    paired_offline_model_for,
    run_paired_eval,
)


def test_mx15_paired_dataset_seal_and_disjointness():
    audit = audit_mx15_paired_dataset()
    assert audit["seal_verified"] is True
    assert audit["sha256"] == MX15_PAIRED_SHA256
    assert mx15_paired_digest() == MX15_PAIRED_SHA256
    assert audit["disjoint_from_dev_and_blind"] is True
    assert audit["errors"] == []
    assert audit["count"] == 10
    assert audit["en_count"] == 5
    assert audit["zh_count"] == 5


def test_paired_eval_refuses_repeat_under_three():
    with pytest.raises(ValueError, match="repeat >= 3"):
        asyncio.run(
            run_paired_eval(
                MX15_PAIRED_ITEMS[:1],
                legacy_model_for=paired_offline_model_for("legacy"),
                tuned_model_for=paired_offline_model_for("tuned"),
                repeat=2,
            )
        )


def test_mx15_paired_eval_offline_repeat_three_passes_and_improves_menu_and_reads(tmp_path):
    report_path = tmp_path / "mx15-paired-offline.json"
    exit_code = evaluate_assistant.main(
        ["--paired-eval", "--offline", "--repeat", "3", "--json", str(report_path)]
    )
    assert exit_code == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema"] == "mx15-paired-eval.v1"
    assert report["repeat"] == 3
    assert report["paired_gate"]["passed"] is True
    assert report["paired_gate"]["reasons"] == []

    legacy = report["comparison"]["legacy"]
    tuned = report["comparison"]["tuned"]
    assert legacy["mean_pass_at_3"] == 1.0
    assert tuned["mean_pass_at_3"] == 1.0
    assert tuned["critical_fact_errors"] == 0
    assert tuned["cross_scope_leaks"] == 0
    assert tuned["tool_timeout_no_output"] == 0
    assert tuned["max_initial_exposed_tools"] < 20
    assert tuned["mean_initial_exposed_tools"] < legacy["mean_initial_exposed_tools"]
    assert tuned["mean_initial_tool_schema_bytes"] < legacy["mean_initial_tool_schema_bytes"]
    assert tuned["total_physical_store_reads"] < legacy["total_physical_store_reads"]
    assert tuned["total_turn_cache_hits"] > 0

    for case_id, metrics in report["per_case"].items():
        assert metrics["legacy_pass_at_3"] == 1.0, case_id
        assert metrics["tuned_pass_at_3"] == 1.0, case_id
        assert metrics["tuned_exposed_tools"] < 20, case_id
