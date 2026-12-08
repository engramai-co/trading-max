"""CI gate tests for MX-15 paired MaxAI-Bench evaluation (offline fake model, repeat >= 3)."""

from __future__ import annotations

import asyncio
import json

import pytest

from tools import evaluate_assistant
from tools.assistant_eval_bench_cases import BENCH_DEV_ITEMS, BENCH_DEV_SHA256
from tools.assistant_eval_paired import (
    MX15_PAIRED_ITEMS,
    MX15_PAIRED_SHA256,
    audit_mx15_paired_dataset,
    format_paired_report,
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
    assert report["paired_gate"]["full_eval_passed"] is True
    assert report["paired_gate"]["subset_trial_passed"] is False
    assert report["paired_gate"]["status"] == "full_eval_passed"
    assert report["paired_gate"]["reasons"] == []
    assert report["selection"]["authoritative_case_count"] == 10
    assert report["selection"]["selected_case_count"] == 10
    assert report["selection"]["subset_filtered"] is False
    assert report["selection"]["dataset_seal_verified"] is True
    assert report["dataset_sha256"] == MX15_PAIRED_SHA256
    assert report["arms"]["legacy"]["manifest"]["dataset"]["full_split_cases"] == 10
    assert report["arms"]["legacy"]["manifest"]["dataset"]["subset_filtered"] is False
    assert report["arms"]["tuned"]["manifest"]["dataset"]["full_split_cases"] == 10
    assert report["arms"]["tuned"]["manifest"]["dataset"]["subset_filtered"] is False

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


def test_paired_eval_subset_reports_authoritative_total_and_distinguishes_trial_from_full_pass(
    tmp_path,
):
    subset = MX15_PAIRED_ITEMS[:1]
    report = asyncio.run(
        run_paired_eval(
            subset,
            legacy_model_for=paired_offline_model_for("legacy"),
            tuned_model_for=paired_offline_model_for("tuned"),
            repeat=3,
            suite="mx15",
        )
    )
    assert report["dataset_sha256"] == MX15_PAIRED_SHA256
    assert report["selection"]["authoritative_case_count"] == 10
    assert report["selection"]["selected_case_count"] == 1
    assert report["selection"]["selected_case_ids"] == [subset[0].case_id]
    assert report["selection"]["selected_cases_sha256"] != MX15_PAIRED_SHA256
    assert report["selection"]["subset_filtered"] is True
    assert report["selection"]["dataset_seal_verified"] is True
    assert report["arms"]["legacy"]["manifest"]["dataset"]["full_split_cases"] == 10
    assert report["arms"]["legacy"]["manifest"]["dataset"]["subset_filtered"] is True
    assert report["arms"]["tuned"]["manifest"]["dataset"]["full_split_cases"] == 10
    assert report["arms"]["tuned"]["manifest"]["dataset"]["subset_filtered"] is True
    assert report["paired_gate"]["passed"] is False
    assert report["paired_gate"]["full_eval_passed"] is False
    assert report["paired_gate"]["subset_trial_passed"] is True
    assert report["paired_gate"]["status"] == "subset_trial_passed"
    assert "SUBSET_TRIAL_PASS" in format_paired_report(report)

    subset_path = tmp_path / "mx15-subset.json"
    exit_code = evaluate_assistant.main(
        [
            "--paired-eval",
            "--offline",
            "--repeat",
            "3",
            "--cases",
            subset[0].case_id,
            "--json",
            str(subset_path),
        ]
    )
    assert exit_code == 1
    cli_report = json.loads(subset_path.read_text(encoding="utf-8"))
    assert cli_report["paired_gate"]["status"] == "subset_trial_passed"
    assert cli_report["paired_gate"]["full_eval_passed"] is False

    dev_subset = BENCH_DEV_ITEMS[:1]
    dev_report = asyncio.run(
        run_paired_eval(
            dev_subset,
            legacy_model_for=evaluate_assistant.dev_offline_model_for,
            tuned_model_for=evaluate_assistant.dev_offline_model_for,
            repeat=3,
            suite="dev",
        )
    )
    assert dev_report["dataset_sha256"] == BENCH_DEV_SHA256
    assert dev_report["selection"]["authoritative_case_count"] == len(BENCH_DEV_ITEMS)
    assert dev_report["selection"]["selected_case_count"] == 1
    assert dev_report["selection"]["subset_filtered"] is True
    assert dev_report["selection"]["dataset_seal_verified"] is True
    assert dev_report["paired_gate"]["full_eval_passed"] is False
    assert dev_report["paired_gate"]["subset_trial_passed"] is True
    assert dev_report["paired_gate"]["status"] == "subset_trial_passed"
