"""CI gate tests for MX-15 paired MaxAI-Bench evaluation (offline fake model, repeat >= 3)."""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic_ai.models.function import FunctionModel

from tools import evaluate_assistant
from tools.assistant_eval_bench_cases import BENCH_DEV_ITEMS, BENCH_DEV_SHA256
from tools.assistant_eval_paired import (
    MX15_PAIRED_ITEMS,
    MX15_PAIRED_SHA256,
    _evaluate_paired_gate,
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


def test_paired_eval_blocks_full_pass_when_either_arm_has_execution_failure():
    legacy_factory = paired_offline_model_for("legacy")
    tuned_factory = paired_offline_model_for("tuned")
    first_call = {"raised": False}

    def flaky_legacy_model_for(case_input, workspace):
        base = legacy_factory(case_input, workspace)
        if not first_call["raised"]:
            first_call["raised"] = True

            async def fail_stream(_messages, _info):
                raise RuntimeError("synthetic-provider-error")
                yield ""

            return FunctionModel(stream_function=fail_stream)
        return base

    report = asyncio.run(
        run_paired_eval(
            MX15_PAIRED_ITEMS,
            legacy_model_for=flaky_legacy_model_for,
            tuned_model_for=tuned_factory,
            repeat=3,
            suite="mx15",
        )
    )
    assert report["comparison"]["legacy"]["stream_storage_failures"] >= 1
    assert report["comparison"]["tuned"]["mean_pass_at_3"] == 1.0
    assert report["paired_gate"]["execution_valid"] is False
    assert report["paired_gate"]["passed"] is False
    assert report["paired_gate"]["full_eval_passed"] is False
    assert report["paired_gate"]["subset_trial_passed"] is False
    assert report["paired_gate"]["status"] == "incomplete"
    assert any("legacy" in reason for reason in report["paired_gate"]["reasons"])
    assert "INCOMPLETE" in format_paired_report(report)

    tuned_fail = {"raised": False}

    def flaky_tuned_model_for(case_input, workspace):
        base = tuned_factory(case_input, workspace)
        if not tuned_fail["raised"]:
            tuned_fail["raised"] = True

            async def fail_stream(_messages, _info):
                raise RuntimeError("synthetic-provider-error")
                yield ""

            return FunctionModel(stream_function=fail_stream)
        return base

    subset_report = asyncio.run(
        run_paired_eval(
            MX15_PAIRED_ITEMS[:1],
            legacy_model_for=legacy_factory,
            tuned_model_for=flaky_tuned_model_for,
            repeat=3,
            suite="mx15",
        )
    )
    assert subset_report["paired_gate"]["execution_valid"] is False
    assert subset_report["paired_gate"]["passed"] is False
    assert subset_report["paired_gate"]["full_eval_passed"] is False
    assert subset_report["paired_gate"]["subset_trial_passed"] is False
    assert subset_report["paired_gate"]["status"] == "incomplete"
    assert any("tuned" in reason for reason in subset_report["paired_gate"]["reasons"])

    clean_legacy_summary = {
        "tool_profile": "legacy",
        "manifest": {"repeat": 3},
        "cases": [
            {
                "case_id": "c1",
                "planned_runs": 3,
                "pass^1": 0.6667,
                "pass^3": 0.0,
                "outcomes": {"correct": 2, "wrong": 1, "refused": 0, "ungraded": 0},
                "run_statuses": {"completed": 3},
            }
        ],
        "attempts": [
            {
                "case_id": "c1",
                "run_status": "completed",
                "outcome": "correct" if idx < 2 else "wrong",
                "checks": {"StreamAndStorageIntegrity": True},
                "usage": {"total_tokens": 10},
            }
            for idx in range(3)
        ],
        "zero_tolerance_gates": {
            "cross_scope_leaks": 0,
            "critical_fact_errors": 0,
            "stream_storage_failures": 0,
            "task_errors": 0,
            "run_interrupted": 0,
            "tool_timeout_no_output": 0,
            "judge_errors": 0,
            "pending_human_review": 0,
            "pending_arbitration": 0,
        },
        "menu_and_read_metrics": {
            "mean_initial_exposed_tools": 22.0,
            "max_initial_exposed_tools": 24,
            "mean_initial_tool_schema_bytes": 20000.0,
            "total_physical_store_reads": 12,
            "mean_physical_store_reads": 4.0,
            "total_turn_cache_hits": 0,
        },
        "latency_ms": {"p50": 10.0, "p95": 15.0},
        "total_wall_ms": 50.0,
        "release_rule": {"ci_gate_passed": True},
    }
    clean_tuned_summary = {
        **clean_legacy_summary,
        "tool_profile": "tuned",
        "cases": [
            {
                "case_id": "c1",
                "planned_runs": 3,
                "pass^1": 1.0,
                "pass^3": 1.0,
                "outcomes": {"correct": 3, "wrong": 0, "refused": 0, "ungraded": 0},
                "run_statuses": {"completed": 3},
            }
        ],
        "attempts": [
            {
                "case_id": "c1",
                "run_status": "completed",
                "outcome": "correct",
                "checks": {"StreamAndStorageIntegrity": True},
                "usage": {"total_tokens": 8},
            }
            for _ in range(3)
        ],
        "menu_and_read_metrics": {
            "mean_initial_exposed_tools": 10.0,
            "max_initial_exposed_tools": 12,
            "mean_initial_tool_schema_bytes": 10000.0,
            "total_physical_store_reads": 6,
            "mean_physical_store_reads": 2.0,
            "total_turn_cache_hits": 4,
        },
    }
    clean_gate = _evaluate_paired_gate(
        clean_legacy_summary,
        clean_tuned_summary,
        repeat=3,
        audit={"disjoint_from_dev_and_blind": True, "errors": []},
        subset_filtered=False,
        dataset_seal_verified=True,
        authoritative_case_count=1,
        selected_case_count=1,
        selected_case_ids=("c1",),
    )
    assert clean_gate["execution_valid"] is True
    assert clean_gate["full_eval_passed"] is True
    assert clean_gate["status"] == "full_eval_passed"
