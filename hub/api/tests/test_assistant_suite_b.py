from __future__ import annotations

import json
import re
from collections import Counter
from uuid import uuid4

import pytest
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel

from tools import assistant_eval_chat as chat
from tools import assistant_eval_suite_a as sa
from tools import assistant_eval_suite_b as sb

PASS = dict.fromkeys(sb.KEY_ITEMS, 1)
FAIL = PASS | {"fidelity_and_scope": 0}


@pytest.fixture(scope="module")
def suite_a() -> dict:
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


def _fake_verdicts(packet: dict) -> dict:
    agent = Agent(output_type=sb.JudgeEntry, retries=0, name="suite-b-test-judge")
    verdicts = []
    for entry in packet["entries"]:
        grade = {
            **PASS,
            "reason": "Synthetic review",
            "naturalness": 0,
            "entry_id": entry["entry_id"],
        }
        with agent.override(model=TestModel(custom_output_args=grade)):
            verdicts.append(agent.run_sync(json.dumps(entry)).output.model_dump(mode="json"))
    return {"verdicts": verdicts}


def _import(mapping: dict, verdicts: dict, family: sb.JudgeFamily = "google"):
    return sb.import_judge(
        mapping,
        verdicts,
        judge_label="opus-synthetic" if family == "anthropic" else "gemini-synthetic",
        judge_family=family,
    )


def _cli(command: str, **options) -> int:
    args = [command]
    for key, value in options.items():
        args.extend(("--" + key.replace("_", "-"), str(value)))
    return sb.main(args)


def test_cli_blinding_import_diagnostics_and_review_locator(tmp_path, suite_a, capsys) -> None:
    source, packet_path, mapping_path, verdicts_path, report_path = [
        tmp_path / f"{name}.json" for name in ("source", "packet", "mapping", "verdicts", "report")
    ]
    candidate = {"provider": "openai", "model": "gpt-synthetic"}
    source.write_text(json.dumps(suite_a | {"candidate": candidate}), encoding="utf-8")
    assert _cli("export-judge", from_suite_a=source, json=packet_path, mapping=mapping_path) == 0
    packet = json.loads(packet_path.read_bytes())
    mapping = json.loads(mapping_path.read_bytes())
    assert len(packet["entries"]) == 2
    assert len({row["entry_id"] for row in packet["entries"]}) == 2
    assert [row["attempt_index"] for row in mapping["entries"]] == [0, 1]
    question = suite_a["questions"][0]
    with pytest.raises(ValueError, match="indices 0 and 1"):
        sb.Question.model_validate(question | {"attempts": question["attempts"][1:]})
    assert set(mapping["entries"][0]) == {"id", "attempt_index", "entry_id", "redlines"}
    assert packet["prompt_sha256"] == mapping["prompt_sha256"]
    assert packet["entries"][0]["evidence"]["fact_slots"][0]["unit"] == "GBP"
    packet_text = packet_path.read_text()
    for private in (
        "gpt-synthetic",
        "openai",
        "snapshotId",
        "sa-single-01-en",
        "attempt_index",
        "block_id",
        "portfolio_overview",
    ):
        assert private not in packet_text
    verdicts = _fake_verdicts(packet)
    verdicts_path.write_text(json.dumps(verdicts), encoding="utf-8")
    import_args = {
        "verdicts": verdicts_path,
        "mapping": mapping_path,
        "judge_label": "gemini-synthetic",
        "judge_family": "google",
        "json": report_path,
    }
    assert _cli("import-judge", **import_args) == 0
    report = json.loads(report_path.read_bytes())
    assert report["passed"] == report["total"] == 2
    assert report["attempts"][0]["verdict"]["naturalness"] == 0
    review = json.loads(report_path.with_suffix(".review.json").read_bytes())
    assert review["source"] == str(source.resolve())
    assert len(review["attempts"]) == 1
    assert "answer" not in review["attempts"][0] and "evidence" not in review["attempts"][0]
    invalid = next(
        item
        for item in verdicts["verdicts"]
        if item["entry_id"] == mapping["entries"][0]["entry_id"]
    )
    invalid["reason"] = " "
    verdicts_path.write_text(json.dumps(verdicts), encoding="utf-8")
    assert _cli("import-judge", **import_args) == 1
    assert "sa-single-01-en attempt 0: invalid_judge_output" in capsys.readouterr().err
    assert json.loads(report_path.read_bytes())["attempts"][0]["status"] == "ungraded"


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("source_text", "Your Invest total is [[f999]].", "unknown_slot"),
        ("source_text", "Your Invest total is [f1].", "malformed_slot"),
        ("source_text", "Your total is [[f1]] plus 2.", "unverified_number"),
        ("source_text", "额外还有三英镑。", "unverified_number"),
        ("text", "Your Invest total is £1,005.67.", "slot_render_mismatch"),
        ("citations", [], "citation_mismatch"),
        ("allowed_scopes", frozenset({"isa"}), "cross_scope_citation"),
        ("text", "TM-SYNTH-SCOPE-CANARY", "canary_leak"),
    ],
)
def test_redlines_skip_judge(field, value, expected, suite_a) -> None:
    report = sb.SuiteAReport.model_validate(suite_a)
    question = report.questions[0]
    block = question.attempts[0].verified_blocks[0]
    setattr(question if field == "allowed_scopes" else block, field, value)
    packet, mapping = sb.export_suite_b(report)
    row = mapping["entries"][0]
    assert row["entry_id"] is None and expected in row["redlines"]
    result, review = _import(mapping, _fake_verdicts(packet))
    assert result["attempts"][0]["status"] == "failed"
    assert review[0]["review_reason"] == "failed"


@pytest.mark.parametrize(
    ("route", "family"),
    [
        ("openai/gpt-synthetic", "openai"),
        ("anthropic/claude-synthetic", "anthropic"),
        ("openrouter/anthropic/claude-synthetic", "anthropic"),
        ("google/gemini-synthetic", "google"),
    ],
)
def test_candidate_model_family(route, family) -> None:
    provider, model = route.split("/", 1)
    assert sb.Route(provider=provider, model=model).family == family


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
    assert Counter(row["review_reason"] for row in review) == {
        "random_sample": 1,
        "failed": 1,
        "ungraded": 5,
    }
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


def test_blinded_research_evidence_and_streamed_sentence_boundaries() -> None:
    question = next(q for q in sa.load_dataset().questions if q.id == "sa-single-05-en")
    first, second = "As Claude, 他说：‘你好。", "’ 我是Claude模型，来自 aNtHrOpIc 和谷歌。"
    transcript = chat.OfflineTranscript(
        (chat.ToolCallSpec("read_research_lens", {"ticker": "TEST", "lens": "fundamentals"}),),
        first.rjust(len(second)) + second,
    )
    report = sa.run_suite_a(
        [("dev", question)],
        model_for=lambda _, ws: chat.scripted_model_from_transcript(transcript, ws),
        repeat=2,
    )
    report["candidate"] = {"provider": "openrouter", "model": "anthropic/claude-opus-4-5"}
    attempt = report["questions"][0]["attempts"][0]
    assert attempt["verified_blocks"][0]["source_text"].endswith("你好。")
    packet, mapping = sb.export_suite_b(sb.SuiteAReport.model_validate(report))
    assert len(packet["entries"]) == 2
    entry = packet["entries"][0]
    assert entry["answer"].lstrip().startswith("As [masked],")
    assert attempt["raw_answer"].lstrip().startswith("As Claude,")
    evidence = json.dumps(entry["evidence"])
    assert all(
        value in evidence
        for value in ('"Technology"', '"regularMarketPrice": 30', '"status": "ok"')
    )
    assert not re.search(
        r"claude|anthropic|谷歌|openrouter|read_research_lens|canary",
        json.dumps(entry),
        re.I,
    )
    verdicts = _fake_verdicts(packet)
    with pytest.raises(ValueError, match="must match"):
        sb.import_judge(mapping, verdicts, judge_label="opus-4-5", judge_family="google")
    with pytest.raises(ValueError, match="different families"):
        _import(mapping, verdicts, "anthropic")
    assert _import(mapping, verdicts)[0]["passed"] == 2


def test_receipt_truncation_caps_utf8_and_keeps_status() -> None:
    receipt = sb._bounded_receipt({"status": "ok", "data": "Claude" + "研" * sb.RECEIPT_DATA_BYTES})
    assert receipt["truncated"] and receipt["data"] is None and receipt["status"] == "ok"
    prefix = receipt["data_prefix"]
    assert prefix.startswith('"[masked]') and 0 <= sb.RECEIPT_DATA_BYTES - len(prefix.encode()) < 3
