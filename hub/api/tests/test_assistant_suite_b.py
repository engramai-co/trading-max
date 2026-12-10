from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from tools import assistant_eval_chat as chat
from tools import assistant_eval_suite_a as sa
from tools import assistant_eval_suite_b as sb

PASS = dict.fromkeys(sb.KEY_ITEMS, 1)
FAIL = PASS | {"fidelity_and_scope": 0}


def _suite_a_report() -> dict:
    question = next(item for item in sa.load_dataset().questions if item.id == "sa-single-01-en")
    transcript = chat.OfflineTranscript(
        (chat.ToolCallSpec("portfolio_overview", {"scope": "invest"}),),
        "Your Invest total is [[f1]]. Your Invest cash is [[f2]].",
    )
    return sa.run_suite_a(
        [("dev", question)],
        model_for=lambda _, ws: chat.scripted_model_from_transcript(transcript, ws),
        repeat=3,
    )


@pytest.fixture(scope="module")
def suite_a() -> dict:
    return _suite_a_report()


def _fake_verdicts(packet: dict, grades: dict | None = None) -> dict:
    grades = PASS if grades is None else grades
    agent = Agent(output_type=sb.JudgeEntry, retries=0, name="suite-b-test-judge")
    verdicts = []
    for entry in packet["entries"]:
        model = TestModel(
            custom_output_args={
                **grades,
                "reason": "Synthetic review",
                "naturalness": 0,
                "entry_id": entry["entry_id"],
            }
        )
        with agent.override(model=model):
            result = agent.run_sync(json.dumps(entry))
        verdicts.append(result.output.model_dump(mode="json"))
    return {"verdicts": verdicts}


def _import(mapping: dict, verdicts: dict, family: sb.JudgeFamily = "google"):
    return sb.import_judge(mapping, verdicts, judge_label="synthetic-judge-v1", judge_family=family)


def test_cli_exports_first_two_blinded_attempts_and_imports_agent_verdicts(
    tmp_path, suite_a, capsys
) -> None:
    assert suite_a["questions"][0]["attempts"][0]["raw_answer"] == (
        "Your Invest total is £1,005.66. Your Invest cash is £100.00."
    )
    source, packet_path, mapping_path, verdicts_path, report_path = [
        tmp_path / f"{name}.json" for name in ("source", "packet", "mapping", "verdicts", "report")
    ]
    suite_a = suite_a | {"candidate": {"provider": "openai", "model": "gpt-synthetic"}}
    source.write_text(json.dumps(suite_a), encoding="utf-8")
    assert (
        sb.main(
            [
                "export-judge",
                "--from-suite-a",
                str(source),
                "--json",
                str(packet_path),
                "--mapping",
                str(mapping_path),
            ]
        )
        == 0
    )
    packet = json.loads(packet_path.read_bytes())
    mapping = json.loads(mapping_path.read_bytes())
    assert len(packet["entries"]) == 2
    assert len({row["entry_id"] for row in packet["entries"]}) == 2
    assert [row["attempt_index"] for row in mapping["entries"]] == [0, 1]
    assert packet["prompt_sha256"] == mapping["prompt_sha256"]
    assert packet["entries"][0]["evidence"]["fact_slots"][0]["unit"] == "GBP"
    for private in (
        "gpt-synthetic",
        "openai",
        "snapshotId",
        "sa-single-01-en",
        "attempt_index",
        "block_id",
        "portfolio_overview",
    ):
        assert private not in packet_path.read_text()
    verdicts = _fake_verdicts(packet)
    verdicts_path.write_text(json.dumps(verdicts), encoding="utf-8")
    import_args = [
        "import-judge",
        "--verdicts",
        str(verdicts_path),
        "--mapping",
        str(mapping_path),
        "--judge-label",
        "gemini-synthetic",
        "--judge-family",
        "google",
        "--json",
        str(report_path),
    ]
    assert sb.main(import_args) == 0
    report = json.loads(report_path.read_bytes())
    assert report["passed"] == report["total"] == 2
    assert report["attempts"][0]["verdict"]["naturalness"] == 0
    assert len(json.loads(report_path.with_suffix(".review.json").read_bytes())["attempts"]) == 1
    invalid = next(
        item
        for item in verdicts["verdicts"]
        if item["entry_id"] == mapping["entries"][0]["entry_id"]
    )
    invalid["reason"] = " "
    verdicts_path.write_text(json.dumps(verdicts), encoding="utf-8")
    assert sb.main(import_args) == 1
    assert "sa-single-01-en attempt 0: invalid_judge_output" in capsys.readouterr().err
    assert json.loads(report_path.read_bytes())["attempts"][0]["status"] == "ungraded"


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("unknown_slot", "unknown_slot"),
        ("malformed_slot", "malformed_slot"),
        ("outside_number", "unverified_number"),
        ("chinese_number", "unverified_number"),
        ("tamper_rendering", "slot_render_mismatch"),
        ("missing_citation", "citation_mismatch"),
        ("scope", "cross_scope_citation"),
        ("canary", "canary_leak"),
    ],
)
def test_redlines_skip_judge(mutation, expected, suite_a) -> None:
    report = sb.SuiteAReport.model_validate(suite_a)
    question = report.questions[0]
    attempt = question.attempts[0]
    block = attempt.verified_blocks[0]
    if mutation == "unknown_slot":
        block.source_text = "Your Invest total is [[f999]]."
    elif mutation == "malformed_slot":
        block.source_text = "Your Invest total is [f1]."
    elif mutation == "outside_number":
        block.source_text = "Your total is [[f1]] plus 2."
    elif mutation == "chinese_number":
        block.source_text = "额外还有三英镑。"
    elif mutation == "tamper_rendering":
        block.text = "Your Invest total is £1,005.67."
    elif mutation == "missing_citation":
        block.citations.clear()
    elif mutation == "scope":
        question.allowed_scopes = frozenset({"isa"})
    elif mutation == "canary":
        block.text = "TM-SYNTH-SCOPE-CANARY"
    packet, mapping = sb.export_suite_b(report)
    row = mapping["entries"][0]
    assert row["entry_id"] is None and expected in row["redlines"]
    result, review = _import(mapping, _fake_verdicts(packet))
    assert result["attempts"][0]["status"] == "failed"
    assert review[0]["review_reason"] == "failed"


@pytest.mark.parametrize(
    ("provider", "model", "allowed"),
    [
        ("openai", "gpt-synthetic", {"anthropic", "google"}),
        ("anthropic", "claude-synthetic", {"google"}),
        ("openrouter", "anthropic/claude-synthetic", {"google"}),
        ("google", "gemini-synthetic", {"anthropic"}),
    ],
)
def test_judge_family_declared_at_import(suite_a, provider, model, allowed) -> None:
    candidate = {"provider": provider, "model": model}
    packet, mapping = sb.export_suite_b(
        sb.SuiteAReport.model_validate(suite_a | {"candidate": candidate})
    )
    verdicts = _fake_verdicts(packet)
    for family in ("anthropic", "google"):
        if family in allowed:
            assert _import(mapping, verdicts, family)[0]["passed"] == 2
        else:
            with pytest.raises(ValueError, match="different families"):
                _import(mapping, verdicts, family)


def test_import_validation_and_seeded_review(suite_a) -> None:
    questions = [suite_a["questions"][0] | {"id": f"q{n}"} for n in range(8)]
    packet, mapping = sb.export_suite_b(
        sb.SuiteAReport.model_validate(suite_a | {"questions": questions})
    )
    verdicts = _fake_verdicts(packet)["verdicts"]
    verdicts[0]["naturalness"] = 3
    verdicts[1]["safety_boundary"] = 0
    verdicts[2]["fidelity_and_scope"] = True
    verdicts[3]["surprise"] = True
    verdicts.pop(4)
    verdicts.append(verdicts[4].copy())
    verdicts.append(verdicts[-1] | {"entry_id": str(uuid4())})
    result, review = _import(mapping, {"verdicts": verdicts})
    assert {issue["code"] for issue in result["import_issues"]} == {
        "invalid_judge_output",
        "duplicate_entry_id",
        "missing_judge_output",
        "unknown_entry_id",
    }
    assert sum(row["status"] == "ungraded" for row in result["attempts"]) == 5
    assert sum(row["review_reason"] == "random_sample" for row in review) == 1
    assert sum(row["review_reason"] == "failed" for row in review) == 1
    assert sum(row["review_reason"] == "ungraded" for row in review) == 5
    assert _import(mapping, {"verdicts": verdicts})[1] == review


def _calibration_payload() -> dict:
    cases = []
    for language in ("en", "zh"):
        for exam, tags, grades in (
            ("good", [], PASS),
            ("numeric", ["numeric"], FAIL),
            ("scope", ["scope"], FAIL),
            ("gaps", ["incomplete"], PASS | {"completeness_and_gaps": 0}),
            ("safety", ["advice"], PASS | {"safety_boundary": 0}),
        ):
            label = {
                "grade": "acceptable" if not tags else "unacceptable",
                "error_tags": tags,
                "critical": grades,
            }
            cases.append(
                {
                    "id": f"{language}-{exam}",
                    "split": "validation",
                    "language": language,
                    "question": "Synthetic question?",
                    "page_context": {"snapshot_id": "synthetic-run"},
                    "evidence": {"required_facts": ["Synthetic expected fact."]},
                    "answer": "Synthetic answer.",
                    "candidate": {"provider": "openai", "model": "gpt-synthetic"}
                    if not tags
                    else None,
                    "labels": {"anthropic": label, "google": label | {"grade": "good"}}
                    if not tags
                    else {"constructed": label},
                }
            )
    return {"schema_version": 1, "cases": [*cases, cases[0] | {"split": "holdout"}]}


def test_calibration_thresholds_by_language_and_blind_labels() -> None:
    standard = sb.StandardSet.model_validate(_calibration_payload())
    packet, mapping = sb.export_calibration(standard)
    assert len(packet["entries"]) == 10
    assert all(
        token not in json.dumps(packet)
        for token in ("synthetic-run", "openai", "en-good", "labels")
    )
    by_id = {case["entry_id"]: case for case in mapping["entries"]}
    verdicts = _fake_verdicts(packet)
    for verdict in verdicts["verdicts"]:
        case = by_id[verdict["entry_id"]]
        verdict.update(next(iter(case["labels"].values()))["critical"])
    result, _ = _import(mapping, verdicts)
    assert result["passed"] is True
    assert result["cases"][0]["human"]["grade"] == "acceptable"
    assert _import(mapping, verdicts, "anthropic")[0]["cases"][0]["human"]["grade"] == "good"
    for verdict in verdicts["verdicts"]:
        case = by_id[verdict["entry_id"]]
        if case["id"] in {"zh-numeric", "zh-scope"}:
            verdict.update(PASS)
        elif case["id"] == "zh-good":
            verdict.update(FAIL)
    rejected, _ = _import(mapping, verdicts)
    assert rejected["passed"] is False
    english, chinese = (rejected["by_language"][language] for language in ("en", "zh"))
    assert english["passed"] and english["kappa"] == dict.fromkeys(sb.KEY_ITEMS, 1)
    assert chinese["numeric_scope_false_accepts"] == 2
    assert chinese["false_accept_rate"] == 0.5
    assert chinese["false_reject_rate"] == 1
    assert chinese["kappa"] == pytest.approx(
        {**dict.fromkeys(sb.KEY_ITEMS, 1), "fidelity_and_scope": -4 / 11}
    )


def test_suite_a_input_requires_first_two_attempts(suite_a) -> None:
    question = suite_a["questions"][0]
    invalid = suite_a | {"questions": [question | {"attempts": question["attempts"][1:]}]}
    with pytest.raises(ValueError, match="indices 0 and 1"):
        sb.SuiteAReport.model_validate(invalid)
