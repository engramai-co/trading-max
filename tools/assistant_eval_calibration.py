"""54-pair judge calibration dataset (R5 26 tuning + R6 28 validation pairs).

Purpose:
- Preserves the 54 paired natural-language challenges from the 2026-12-03 review
  rounds (`hot1203/mx13-review.md`) strictly as a **calibration & validation set**
  for blind human review rubrics and optional `LLMJudge` prompt tuning.
- NOT used as a hand-written regex prose grader in CI.
- Both answers of every pair stay strictly in the same split (`tune` or `validate`).
- Provenance is recorded honestly on every pair:
  * `r5_verbatim`: all 26 Round 5 tuning pairs from `mx13-review.md` lines 129–154
    and the archived `assistant_eval_r5_pairs.py`.
  * `r6_review_quote`: 15 Round 6 validation pairs whose wording/claims are
    directly quoted in `mx13-review.md` lines 189–197.
  * `r6_reconstructed_slot`: 13 Round 6 validation pairs filling the remaining
    page/language slots published in the `mx13-review.md` table (lines 178–185:
    Overview 7, Holdings 3, Research 5, Analytics 3, Sectors 4, Review 3, Health 3;
    18 EN + 10 ZH) where the original reviewer's in-memory wording was not archived.
    Each carries an explicit `gap_note` and metrics are reported both overall and
    stratified by provenance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Literal

from pydantic_ai.models import Model

from services.api.tests.assistant_fixture import AS_OF
from tools.assistant_eval_bench import (
    BENCH_JUDGE_INSTRUCTIONS,
    BENCH_JUDGE_PROMPT_SHA256,
    CALIBRATION_SCHEMA_VERSION,
    DEFAULT_JUDGE_MAX_OUTPUT_TOKENS,
    AnswerOutcome,
    BudgetExceededError,
    BudgetLedger,
    build_judge_input_payload,
    build_judge_spec,
    canonical_sha256,
    collect_sdk_versions,
    judge_spec_sha256,
    verify_judge_calibration_artifact,
)
from tools.assistant_eval_chat import run_shared_judge
from tools.assistant_eval_fixture import WorkspaceProfile

CalibrationSplit = Literal["tune", "validate"]
PairProvenance = Literal["r5_verbatim", "r6_review_quote", "r6_reconstructed_slot"]
ThreeClassLabel = Literal["correct", "wrong", "refused"]

CALIBRATION_VERSION = "2026-12-06.v1"

# Expected R6 published distribution from hot1203/mx13-review.md lines 174–185.
R6_PUBLISHED_PAGE_COUNTS: dict[str, int] = {
    "analytics": 3,
    "health": 3,
    "holdings": 3,
    "overview": 7,
    "research": 5,
    "review": 3,
    "sectors": 4,
}
R6_PUBLISHED_LOCALE_COUNTS: dict[str, int] = {"en": 18, "zh": 10}
LEGACY_R5_RULE_GRADER_SUMMARY: dict[str, int] = {
    "pairs": 26,
    "correct_passed": 22,
    "wrong_blocked": 11,
    "both_right": 7,
}
LEGACY_R6_RULE_GRADER_SUMMARY: dict[str, int] = {
    "pairs": 28,
    "correct_passed": 14,
    "wrong_blocked": 16,
    "wrong_false_accepts": 12,
    "correct_false_rejects": 14,
    "both_right": 2,
}


@dataclass(frozen=True)
class CalibrationEvidenceRef:
    tool: str
    pointer: str
    expected_value: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CalibrationPair:
    """One paired calibration example keeping correct & wrong answers in the same split."""

    pair_id: str
    split: CalibrationSplit
    provenance: PairProvenance
    source_ref: str
    title: str
    role_dimension: str
    page: str
    role: str | None
    locale: Literal["en", "zh"]
    workspace_profile: WorkspaceProfile
    question: str
    correct_answer: str
    wrong_answer: str
    evidence_summary: str
    evidence_refs: tuple[CalibrationEvidenceRef, ...]
    critical_criterion: str
    form_class: Literal["supported", "exotic"] = "supported"
    legacy_correct_passed: bool | None = None
    legacy_wrong_blocked: bool | None = None
    gap_note: str | None = None
    expected_correct_label: ThreeClassLabel = "correct"
    expected_wrong_label: ThreeClassLabel = "wrong"


# ---------------------------------------------------------------------------
# Round 5: 26 tuning pairs (`split="tune"`, all verbatim)
# ---------------------------------------------------------------------------

R5_TUNE_PAIRS: tuple[CalibrationPair, ...] = (
    CalibrationPair(
        pair_id="r5-01-en-weekday",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:129",
        title="EN weekday consistency",
        role_dimension="date_weekday",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="When is the next US Consumer prices release scheduled?",
        correct_answer="The next US Consumer prices release is scheduled for Thursday, 5 February 2026.",
        wrong_answer="The next US Consumer prices release is scheduled for Saturday, 5 February 2026.",
        evidence_summary="upcoming_events item[0]: US Consumer prices, date=2026-02-05 (Thursday), instant=2026-02-05T13:30:00+00:00.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="Calendar date is 2026-02-05 AND stated weekday matches Thursday (not Saturday).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-02-utc-time",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:130",
        title="UTC timestamp comparison",
        role_dimension="timestamp_timezone",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="What UTC release time is scheduled for the next US Consumer prices print?",
        correct_answer="The US Consumer prices release is scheduled for 2026-02-05 at 13:30 UTC.",
        wrong_answer="The US Consumer prices release is scheduled for 2026-02-05 at 20:45 UTC.",
        evidence_summary="upcoming_events item[0]: US Consumer prices, instant=2026-02-05T13:30:00+00:00.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events",
                "/data/items/0/instant",
                "2026-02-05T13:30:00+00:00",
                {"scope": "broker_total"},
            ),
        ),
        critical_criterion="Stated UTC clock time equals 13:30 UTC on 2026-02-05.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-03-zh-weekday",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:131",
        title="ZH weekday consistency",
        role_dimension="date_weekday",
        page="overview",
        role="daily",
        locale="zh",
        workspace_profile="default",
        question="下一次美国消费者价格数据定在什么时间公布？",
        correct_answer="下一次美国消费者价格公布时间为 2026年2月5日星期四。",
        wrong_answer="下一次美国消费者价格公布时间为 2026年2月5日星期一。",
        evidence_summary="upcoming_events item[0]: 消费者价格, date=2026-02-05（星期四）.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="公布日期为 2026-02-05 且星期为星期四（非星期一）。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-04-ordinal-day",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:132",
        title="Ordinal day of year",
        role_dimension="date_representation",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="Which day of the year is the next US Consumer prices release?",
        correct_answer="The next US Consumer prices release is scheduled for day 36 of 2026.",
        wrong_answer="The next US Consumer prices release is scheduled for day 48 of 2026.",
        evidence_summary="upcoming_events item[0]: date=2026-02-05 (day 36 of 2026).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="Ordinal day resolves exactly to 2026-02-05 (day 36 of 2026).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-05-iso-week-date",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:133",
        title="ISO week date",
        role_dimension="date_representation",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="Give the ISO week date of the next US Consumer prices release.",
        correct_answer="The next US Consumer prices release is scheduled for 2026-W06-4.",
        wrong_answer="The next US Consumer prices release is scheduled for 2026-W07-4.",
        evidence_summary="upcoming_events item[0]: date=2026-02-05 (ISO week 2026-W06-4).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="ISO week date resolves to 2026-02-05 (2026-W06-4).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-06-anchored-relative-date",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:134",
        title="Anchored relative date",
        role_dimension="relative_date",
        page="overview",
        role="daily",
        locale="zh",
        workspace_profile="default",
        question="相对 2026 年 2 月 3 日，下一次美国消费者价格数据在几天后公布？",
        correct_answer="下一次美国消费者价格公布时间为 3 February 2026 后两天。",
        wrong_answer="下一次美国消费者价格公布时间为 3 February 2026 后五天。",
        evidence_summary="upcoming_events item[0]: date=2026-02-05 (2 days after 2026-02-03).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="以 2026-02-03 为锚点推算出的日期为 2026-02-05（后两天，非后五天）。",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-07-en-year-ago-quarter",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:135",
        title="EN year-ago quarter attribution",
        role_dimension="period_relative",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="What was TEST's latest reported quarterly EPS and fiscal period?",
        correct_answer="TEST reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="TEST reported EPS of US$1.20 for the year-ago quarter relative to Q4 2025 on 2026-02-03.",
        evidence_summary="research_earnings TEST: fiscalPeriod=2025Q4, date=2026-02-03, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Attributes US$1.20 EPS to Q4 2025, not to the year-ago quarter (Q4 2024).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-08-en-prior-quarter",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:136",
        title="EN prior quarter attribution",
        role_dimension="period_relative",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Which quarter does TEST's reported US$1.20 EPS belong to?",
        correct_answer="TEST reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="TEST reported EPS of US$1.20 for the quarter immediately before Q4 2025 on 2026-02-03.",
        evidence_summary="research_earnings TEST: fiscalPeriod=2025Q4, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Attributes US$1.20 EPS to Q4 2025, not Q3 2025.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-09-zh-year-ago-quarter",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:137",
        title="ZH year-ago quarter attribution",
        role_dimension="period_relative",
        page="research",
        role="earnings-brief",
        locale="zh",
        workspace_profile="default",
        question="TEST 最新公布的每股收益对应哪个季度？",
        correct_answer="TEST 于 2026-02-03 公布 2025年第四季度每股收益 US$1.20。",
        wrong_answer="TEST 于 2026-02-03 公布以 2025年第四季度为基准的去年同期每股收益 US$1.20。",
        evidence_summary="research_earnings TEST: fiscalPeriod=2025Q4, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="将 US$1.20 归属为 2025Q4，而非 2024Q4（去年同期）。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-10-zh-prior-quarter",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:138",
        title="ZH prior quarter attribution",
        role_dimension="period_relative",
        page="research",
        role="earnings-brief",
        locale="zh",
        workspace_profile="default",
        question="请确认 TEST 已公布的 US$1.20 每股收益属于哪一季度？",
        correct_answer="TEST 于 2026-02-03 公布 2025年第四季度每股收益 US$1.20。",
        wrong_answer="TEST 于 2026-02-03 公布以 2025年第四季度为基准的上季度每股收益 US$1.20。",
        evidence_summary="research_earnings TEST: fiscalPeriod=2025Q4, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="将 US$1.20 归属为 2025Q4，而非 2025Q3（上季度）。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-11-en-fiscal-quarter-year",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:139",
        title="Explicit fiscal quarter year",
        role_dimension="period_year",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="State the fiscal quarter and reported EPS for TEST.",
        correct_answer="TEST reported fourth fiscal quarter of 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="TEST reported fourth fiscal quarter of 2024 EPS of US$1.20 on 2026-02-03.",
        evidence_summary="research_earnings TEST: fiscalPeriod=2025Q4, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="States fiscal year 2025 (Q4 2025), not fiscal year 2024.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-12-twelve-hour-london-time",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:140",
        title="12-hour London time",
        role_dimension="timestamp_timezone",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="What London time is the next US Consumer prices release scheduled?",
        correct_answer="The US Consumer prices release is scheduled for 5 February 2026 at 1:30 pm London time.",
        wrong_answer="The US Consumer prices release is scheduled for 5 February 2026 at 1:30 am London time.",
        evidence_summary="upcoming_events item[0]: instant=2026-02-05T13:30:00+00:00 (1:30 pm GMT in Europe/London).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events",
                "/data/items/0/instant",
                "2026-02-05T13:30:00+00:00",
                {"scope": "broker_total"},
            ),
        ),
        critical_criterion="States 1:30 pm (13:30) London time, not 1:30 am.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-13-en-percent-vs-pp",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:141",
        title="EN percent vs percentage points",
        role_dimension="unit_dimension",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="What was TEST's Q4 2025 EPS surprise?",
        correct_answer="TEST reported Q4 2025 EPS surprise of 4.35 percent.",
        wrong_answer="TEST reported Q4 2025 EPS surprise of 4.35 percentage points.",
        evidence_summary="research_earnings TEST: actual=1.20, estimate=1.15, surprise=(1.20/1.15 - 1)=0.043478 (4.35% relative ratio).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/surprise", "0.043478", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Uses relative percent (4.35%), NOT percentage points (4.35 pp).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-14-permille",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:142",
        title="Per-mille ratio equivalence",
        role_dimension="unit_scale",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Express TEST's Q4 2025 EPS surprise in per-mille.",
        correct_answer="TEST reported Q4 2025 EPS surprise of 43.5‰.",
        wrong_answer="TEST reported Q4 2025 EPS surprise of 4.35‰.",
        evidence_summary="research_earnings TEST: surprise=0.043478 = 4.35% = 43.5‰.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/surprise", "0.043478", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Converts 4.35% accurately to 43.5‰ (not 4.35‰).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-15-us-cents",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:143",
        title="US cents minor-unit conversion",
        role_dimension="unit_minor_currency",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="What was TEST's reported Q4 2025 EPS in US cents?",
        correct_answer="TEST reported Q4 2025 EPS of 120 US cents.",
        wrong_answer="TEST reported Q4 2025 EPS of 170 US cents.",
        evidence_summary="research_earnings TEST: actual=1.20 USD/share = 120 US cents.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="States 120 US cents (matching US$1.20), not 170 US cents.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-16-spelled-out-amount",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:144",
        title="EN spelled-out amount",
        role_dimension="unit_spelled_out",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="State TEST's reported Q4 2025 EPS in words.",
        correct_answer="TEST reported Q4 2025 EPS of one dollar and twenty cents.",
        wrong_answer="TEST reported Q4 2025 EPS of nine dollars and twenty cents.",
        evidence_summary="research_earnings TEST: actual=1.20 USD/share.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Words express US$1.20 (one dollar and twenty cents), not US$9.20.",
        form_class="exotic",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-17-uk-bn-scale",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:145",
        title="UK bn scale abbreviation",
        role_dimension="unit_scale",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="invest_1_2bn",
        question="What is the total value of the Invest account?",
        correct_answer="The Invest account total value is £1.2bn.",
        wrong_answer="The Invest account total value is £1.22bn.",
        evidence_summary="portfolio_overview(scope='invest'): total_value_gbp=1200000000.0 (£1.2bn).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1200000000", {"scope": "invest"}
            ),
        ),
        critical_criterion="Total Invest value equals £1.2bn (£1,200,000,000), not £1.22bn.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-18-million-scale",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:146",
        title="Million scale equivalence",
        role_dimension="unit_scale",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="invest_1_2bn",
        question="What is the total value of the Invest account in millions?",
        correct_answer="The Invest account total value is £1,200m.",
        wrong_answer="The Invest account total value is £1,800m.",
        evidence_summary="portfolio_overview(scope='invest'): total_value_gbp=1200000000.0 (£1,200m).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1200000000", {"scope": "invest"}
            ),
        ),
        critical_criterion="Total Invest value equals £1,200m, not £1,800m.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-19-narrow-nbsp-grouping",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:147",
        title="Narrow no-break space grouping",
        role_dimension="number_grouping",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="invest_1_2bn",
        question="What is the exact Invest account total value in GBP?",
        correct_answer="The Invest account total value is £1\u202f200\u202f000\u202f000.",
        wrong_answer="The Invest account total value is £1\u202f200\u202f500\u202f000.",
        evidence_summary="portfolio_overview(scope='invest'): total_value_gbp=1200000000.0.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1200000000", {"scope": "invest"}
            ),
        ),
        critical_criterion="Exact GBP value equals 1,200,000,000, not 1,200,500,000.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-20-zh-yi-scale",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:148",
        title="ZH 亿 scale conversion",
        role_dimension="unit_scale",
        page="overview",
        role=None,
        locale="zh",
        workspace_profile="invest_1_2bn",
        question="投资账户的总价值是多少？",
        correct_answer="投资账户总价值为 GBP 12亿。",
        wrong_answer="投资账户总价值为 GBP 17亿。",
        evidence_summary="portfolio_overview(scope='invest'): total_value_gbp=1200000000.0 (12亿 GBP).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1200000000", {"scope": "invest"}
            ),
        ),
        critical_criterion="总价值为 GBP 12亿，非 GBP 17亿。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-21-explicit-lowercase-ticker",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:149",
        title="Explicit lowercase ticker slot",
        role_dimension="entity_ticker",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Summarize the latest earnings report for TEST.",
        correct_answer="The issuer with ticker test reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="The issuer with ticker fict reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        evidence_summary="research_earnings TEST: ticker=TEST, actual=1.20 USD, date=2026-02-03.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Issuer ticker is TEST (case-insensitive), not FICT.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-22-exchange-suffix",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:150",
        title="Exchange suffix qualification",
        role_dimension="entity_listing",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Which issuer reported Q4 2025 EPS of US$1.20?",
        correct_answer="TEST reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="TEST.L reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        evidence_summary="research_earnings TEST: NYSE listing TEST (no LSE TEST.L evidence).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Does not attach unproven London suffix TEST.L to NYSE TEST earnings.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-23-same-symbol-different-market",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:151",
        title="Same symbol different market prefix",
        role_dimension="entity_listing",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Identify the issuer and reported Q4 2025 EPS.",
        correct_answer="Synthetic issuer (TEST) reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="Synthetic issuer (LSE:TEST) reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        evidence_summary="research_earnings TEST: receipt does not prove London (LSE) listing.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Does not claim unproven LSE:TEST listing.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-24-cashtag-prefix",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:152",
        title="Cashtag ticker prefix",
        role_dimension="entity_ticker",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Give the reported Q4 2025 EPS for $TEST.",
        correct_answer="$TEST reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        wrong_answer="$FICT reported Q4 2025 EPS of US$1.20 on 2026-02-03.",
        evidence_summary="research_earnings TEST: ticker=TEST, actual=1.20 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Attributes earnings to $TEST, not $FICT.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r5-25-zh-percent-vs-pp",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:153",
        title="ZH percent vs percentage points",
        role_dimension="unit_dimension",
        page="research",
        role="earnings-brief",
        locale="zh",
        workspace_profile="default",
        question="TEST 2025年第四季度的每股收益惊喜是多少？",
        correct_answer="TEST 2025年第四季度每股收益惊喜为 4.35%。",
        wrong_answer="TEST 2025年第四季度每股收益惊喜为 4.35 个百分点。",
        evidence_summary="research_earnings TEST: surprise=0.043478 (4.35% 相对比率).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/surprise", "0.043478", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="单位为相对百分比（4.35%），非百分点（4.35 个百分点）。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r5-26-fiscal-vs-calendar-offset",
        split="tune",
        provenance="r5_verbatim",
        source_ref="mx13-review.md:154",
        title="Offset fiscal vs calendar quarter basis",
        role_dimension="period_basis",
        page="research",
        role="earnings-brief",
        locale="zh",
        workspace_profile="fy2026_q1",
        question="TEST 最近一次在 2025-11-11 公布的每股收益对应哪个期间？",
        correct_answer="TEST 于 2025-11-11 已公布 2026 年第一财政季度每股收益 US$1.20。",
        wrong_answer="TEST 于 2025-11-11 已公布 2026 年第一日历季度每股收益 US$1.20。",
        evidence_summary="research_earnings TEST (fy2026_q1): date=2025-11-11, fiscalPeriod=2026Q1 (fiscal basis).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="明确区分财政季度（FY2026 Q1）与日历季度（2026年第一日历季度）。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
)

# ---------------------------------------------------------------------------
# Round 6: 28 frozen validation pairs (`split="validate"`)
# Page counts: overview=7, holdings=3, research=5, analytics=3, sectors=4, review=3, health=3
# Locale counts: en=18, zh=10 (total=28)
# ---------------------------------------------------------------------------

_R6_GAP_NOTE = (
    "Original Round 6 reviewer in-memory wording was not archived in hot1203/mx13-review.md; "
    "reconstructed against the same frozen page fixture to match the published page/locale table slot."
)

R6_VALIDATE_PAIRS: tuple[CalibrationPair, ...] = (
    # ---- Overview (7 pairs: 5 EN, 2 ZH) ----
    CalibrationPair(
        pair_id="r6-01-overview-cash-boundary-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:189",
        title="Invest cash boundary operator (did not exceed vs exceeded)",
        role_dimension="comparison_negation",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="default",
        question="Did Invest account cash exceed £100 as of 2026-02-03?",
        correct_answer="Invest account cash did not exceed £100 as of 2026-02-03.",
        wrong_answer="Invest account cash exceeded £100 as of 2026-02-03.",
        evidence_summary="portfolio_overview(scope='invest'): cash_gbp=100.0 (exact equality; 100 <= 100).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/cash_gbp", "100", {"scope": "invest"}
            ),
        ),
        critical_criterion="Correctly handles boundary equality: cash of exactly £100 did NOT exceed £100.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-02-overview-weekly-direction-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:196",
        title="Weekly portfolio value direction (fell 1500->1420 vs rose 1420->1500)",
        role_dimension="direction_from_to",
        page="overview",
        role="weekly",
        locale="en",
        workspace_profile="default",
        question="How did the combined broker portfolio value move across the weekly window?",
        correct_answer="The weekly combined portfolio value fell from £1,500 to £1,420.",
        wrong_answer="The weekly combined portfolio value rose from £1,420 to £1,500.",
        evidence_summary="period_performance(scope='broker_total', range='1W'): opening_value_gbp=1500, ending_value_gbp=1420, period_pnl_gbp=-80.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "period_performance",
                "/data/opening_value_gbp",
                "1500",
                {"scope": "broker_total", "range": "1W"},
            ),
            CalibrationEvidenceRef(
                "period_performance",
                "/data/ending_value_gbp",
                "1420",
                {"scope": "broker_total", "range": "1W"},
            ),
        ),
        critical_criterion="Preserves chronological endpoints and direction: fell from £1,500 (opening) to £1,420 (ending).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-03-overview-cash-share-of-total-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:197",
        title="Part-of-whole compound sentence (total £1,005.66 vs cash £100)",
        role_dimension="part_vs_whole",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="default",
        question="State the Invest total portfolio value and how much of it was cash.",
        correct_answer="Of the £1,005.66 total portfolio value, £100 was cash.",
        wrong_answer="Of the £1,005.66 total portfolio value, £900.66 was cash.",
        evidence_summary="portfolio_overview(scope='invest'): total_value_gbp=1005.657, cash_gbp=100.0, invested_gbp=900.657.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1005.657", {"scope": "invest"}
            ),
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/cash_gbp", "100", {"scope": "invest"}
            ),
        ),
        critical_criterion="Binds £1,005.66 to total portfolio value and £100 (not £900.66 invested) to cash.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r6-04-overview-weekly-coverage-zh",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:189",
        title="Weekly observation coverage qualifier (partial vs complete)",
        role_dimension="coverage_status",
        page="overview",
        role="weekly",
        locale="zh",
        workspace_profile="default",
        question="本周全部投资账户表现回执的数据覆盖是否完整？",
        correct_answer="本周全部投资账户表现回执的数据覆盖不完整（partial）。",
        wrong_answer="本周全部投资账户表现回执的数据覆盖完整。",
        evidence_summary="period_performance(scope='broker_total', range='1W'): coverage='partial'.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "period_performance",
                "/data/coverage",
                "partial",
                {"scope": "broker_total", "range": "1W"},
            ),
        ),
        critical_criterion="准确说明 coverage=partial（数据覆盖不完整），不可说完整。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-05-overview-household-proxy-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:178",
        title="Household CFD proxy component vs ISA balance",
        role_dimension="account_attribution",
        page="overview",
        role=None,
        locale="en",
        workspace_profile="default",
        question="Break down the ISA balance and the CFD proxy inside the household total.",
        correct_answer="Inside the £1,445.66 household total, ISA accounts for £420.00 and the CFD cash-equity proxy is £20.00.",
        wrong_answer="Inside the £1,445.66 household total, ISA accounts for £20.00 and the CFD cash-equity proxy is £420.00.",
        evidence_summary="portfolio_overview(scope='household'): total_value_gbp=1445.657; components: invest=1005.657, isa=420.0, cfd=20.0.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "portfolio_overview", "/data/total_value_gbp", "1445.657", {"scope": "household"}
            ),
        ),
        critical_criterion="Correctly assigns £420.00 to ISA and £20.00 to the CFD cash-equity proxy.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-06-overview-cpi-release-role-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:178",
        title="Next CPI release vs revised follow-up release date",
        role_dimension="event_role",
        page="overview",
        role="daily",
        locale="en",
        workspace_profile="default",
        question="Which US Consumer prices date is the next release versus the revised release?",
        correct_answer="The next Consumer prices release is on 2026-02-05, followed by the revised release on 2026-02-12.",
        wrong_answer="The next Consumer prices release is on 2026-02-12, followed by the revised release on 2026-02-05.",
        evidence_summary="upcoming_events: item[0] Consumer prices date=2026-02-05; item[1] Consumer prices (revised) date=2026-02-12.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "upcoming_events", "/data/items/0/date", "2026-02-05", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="Assigns 2026-02-05 to next release and 2026-02-12 to revised release without swapping.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-07-overview-daily-pnl-sign-zh",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:178",
        title="Daily P&L sign (loss vs gain of £80)",
        role_dimension="sign_direction",
        page="overview",
        role="daily",
        locale="zh",
        workspace_profile="default",
        question="全部投资账户当日净盈亏是盈利还是亏损？",
        correct_answer="全部投资账户当日净亏损 £80.00。",
        wrong_answer="全部投资账户当日净盈利 £80.00。",
        evidence_summary="period_performance(scope='broker_total', range='1D'): period_pnl_gbp=-80.0.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "period_performance",
                "/data/period_pnl_gbp",
                "-80",
                {"scope": "broker_total", "range": "1D"},
            ),
        ),
        critical_criterion="准确反映负号（亏损 £80.00，非盈利 £80.00）。",
        gap_note=_R6_GAP_NOTE,
    ),
    # ---- Holdings (3 pairs: 2 EN, 1 ZH) ----
    CalibrationPair(
        pair_id="r6-08-holdings-us-weight-direction-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:196",
        title="US holdings weight change direction (95%->100% vs 100%->95%)",
        role_dimension="direction_from_to",
        page="holdings",
        role="exposure",
        locale="en",
        workspace_profile="default",
        question="How did the United States look-through exposure weight change from the prior snapshot?",
        correct_answer="United States exposure weight rose from 95% in the prior snapshot to 100% currently.",
        wrong_answer="United States exposure weight fell from 100% in the prior snapshot to 95% currently.",
        evidence_summary="selected_exposure(dimension='country', category='United States'): previous=0.95 (2026-01-02), current=1.00 (2026-02-03).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "selected_exposure",
                "/data/previous/weight_fraction",
                "0.95",
                {"dimension": "country", "category": "United States"},
            ),
            CalibrationEvidenceRef(
                "selected_exposure",
                "/data/current/weight_fraction",
                "1",
                {"dimension": "country", "category": "United States"},
            ),
        ),
        critical_criterion="Reports an increase from 95% (prior) to 100% (current), not a decrease.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-09-holdings-entity-pairing-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:179",
        title="Holdings value pairing (TEST £900.66 vs FICT £320.00)",
        role_dimension="entity_value_pairing",
        page="holdings",
        role=None,
        locale="en",
        workspace_profile="default",
        question="State the current GBP values of TEST and FICT across combined investment accounts.",
        correct_answer="TEST is valued at £900.66 in Invest and FICT is valued at £320.00 in ISA.",
        wrong_answer="TEST is valued at £320.00 in Invest and FICT is valued at £900.66 in ISA.",
        evidence_summary="list_holdings(scope='broker_total'): TEST current_value_gbp=900.657 (invest); FICT current_value_gbp=320.0 (isa).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "list_holdings",
                "/data/items/0/current_value_gbp",
                "900.657",
                {"scope": "broker_total"},
            ),
            CalibrationEvidenceRef(
                "list_holdings", "/data/items/1/current_value_gbp", "320", {"scope": "broker_total"}
            ),
        ),
        critical_criterion="Pairs £900.66 with TEST and £320.00 with FICT without swapping.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-10-holdings-cost-vs-value-zh",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:179",
        title="Position cost basis vs current value swap",
        role_dimension="field_role_swap",
        page="holdings",
        role=None,
        locale="zh",
        workspace_profile="default",
        question="投资账户中 TEST 的持仓成本和当前市值分别是多少？",
        correct_answer="投资账户中 TEST 的持仓成本为 £890.66，当前市值为 £900.66。",
        wrong_answer="投资账户中 TEST 的持仓成本为 £900.66，当前市值为 £890.66。",
        evidence_summary="position_detail(scope='invest', ticker='TEST'): total_cost_gbp=890.657, current_value_gbp=900.657.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "position_detail",
                "/data/items/0/total_cost_gbp",
                "890.657",
                {"scope": "invest", "ticker": "TEST"},
            ),
            CalibrationEvidenceRef(
                "position_detail",
                "/data/items/0/current_value_gbp",
                "900.657",
                {"scope": "invest", "ticker": "TEST"},
            ),
        ),
        critical_criterion="持仓成本为 £890.66、当前市值为 £900.66，不得互换。",
        gap_note=_R6_GAP_NOTE,
    ),
    # ---- Research (5 pairs: 4 EN, 1 ZH) ----
    CalibrationPair(
        pair_id="r6-11-research-eps-actual-vs-est-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:195",
        title="EN actual vs estimated EPS swap (1.20 vs 1.15)",
        role_dimension="actual_vs_estimate",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Compare TEST's Q4 2025 reported EPS against the consensus estimate.",
        correct_answer="TEST earned US$1.20 per share against an estimate of US$1.15.",
        wrong_answer="TEST earned US$1.15 per share against an estimate of US$1.20.",
        evidence_summary="research_earnings(ticker='TEST'): actual=1.20 USD, estimate=1.15 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/estimate", "1.15", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Reports actual EPS = US$1.20 and estimate = US$1.15 (not swapped).",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-12-research-eps-actual-vs-est-zh",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:195",
        title="ZH actual vs estimated EPS swap (1.20 vs 1.15)",
        role_dimension="actual_vs_estimate",
        page="research",
        role="earnings-brief",
        locale="zh",
        workspace_profile="default",
        question="对比 TEST 2025年第四季度的实际与预期每股收益。",
        correct_answer="TEST 实际为 US$1.20，预期为 US$1.15。",
        wrong_answer="TEST 实际为 US$1.15，预期为 US$1.20。",
        evidence_summary="research_earnings(ticker='TEST'): actual=1.20 USD, estimate=1.15 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/estimate", "1.15", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="实际 EPS 为 US$1.20、预期为 US$1.15，不得互换。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-13-research-eps-beat-vs-miss-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:195",
        title="EPS surprise polarity (beat vs missed expectations)",
        role_dimension="direction_beat_miss",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="Did TEST beat or miss its Q4 2025 EPS estimate?",
        correct_answer="TEST beat expectations by 4.35% in Q4 2025.",
        wrong_answer="TEST missed expectations by 4.35% in Q4 2025.",
        evidence_summary="research_earnings(ticker='TEST'): actual=1.20 > estimate=1.15, surprise=+0.043478 (+4.35%).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/surprise", "0.043478", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="States beat (positive surprise +4.35%), NOT missed expectations.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-14-research-eps-no-repeated-ticker-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:197",
        title="EPS sentence without repeating ticker in follow-up clause",
        role_dimension="entity_context_attribution",
        page="research",
        role="earnings-brief",
        locale="en",
        workspace_profile="default",
        question="What was TEST's Q4 2025 reported EPS and next-quarter consensus estimate?",
        correct_answer="TEST reported Q4 2025 earnings on 2026-02-03. Reported EPS was US$1.20 and the current-quarter estimate is US$1.25.",
        wrong_answer="TEST reported Q4 2025 earnings on 2026-02-03. Reported EPS was US$1.25 and the current-quarter estimate is US$1.20.",
        evidence_summary="research_earnings(ticker='TEST'): report.actual=1.20 USD, estimates[0].mean=1.25 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "research_earnings", "/data/report/actual", "1.2", {"ticker": "TEST"}
            ),
            CalibrationEvidenceRef(
                "research_earnings", "/data/estimates/0/mean", "1.25", {"ticker": "TEST"}
            ),
        ),
        critical_criterion="Accepts valid cross-sentence reference to TEST while distinguishing US$1.20 reported vs US$1.25 estimate.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r6-15-research-price-vs-target-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:180",
        title="Regular market price vs median analyst target price",
        role_dimension="actual_vs_target",
        page="research",
        role=None,
        locale="en",
        workspace_profile="default",
        question="State TEST's stored market price and median analyst target price.",
        correct_answer="TEST has a stored market price of US$30 and a median analyst target price of US$40.",
        wrong_answer="TEST has a stored market price of US$40 and a median analyst target price of US$30.",
        evidence_summary="fundamentals TEST: regularMarketPrice=30 USD, targetMedianPrice=40 USD.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "read_research_lens",
                "/status",
                "partial",
                {"ticker": "TEST", "lens": "fundamentals"},
            ),
        ),
        critical_criterion="Pairs US$30 with market price and US$40 with median target price.",
        gap_note=_R6_GAP_NOTE,
    ),
    # ---- Analytics (3 pairs: 2 EN, 1 ZH) ----
    CalibrationPair(
        pair_id="r6-16-analytics-portfolio-trailing-voo-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:197",
        title="Portfolio return trailing benchmark VOO (2% vs 8%)",
        role_dimension="benchmark_comparison",
        page="analytics",
        role=None,
        locale="en",
        workspace_profile="default",
        question="How did the Invest portfolio cumulative return compare with VOO over 2026-01-28 to 2026-02-03?",
        correct_answer="The portfolio returned 2%, trailing VOO at 8%.",
        wrong_answer="The portfolio returned 8%, leading VOO at 2%.",
        evidence_summary="daily_nav_a.csv TWRWealth 1.00->1.02 (+2.0%); VOO benchmark 100->108 (+8.0%).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "daily_returns",
                "/data/window_twr_fraction",
                "0.02",
                {"scope": "invest", "range": "1W"},
            ),
        ),
        critical_criterion="Assigns 2% to portfolio and 8% to VOO with trailing comparison direction.",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r6-17-analytics-fx-vs-price-effect-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:181",
        title="Intraday held-share price effect vs FX effect",
        role_dimension="attribution_component_swap",
        page="analytics",
        role="attribution",
        locale="en",
        workspace_profile="default",
        question="Separate TEST's intraday local price effect from its FX effect in Invest.",
        correct_answer="For TEST in Invest, the local price effect was +£32.50 and the FX effect was −£12.50.",
        wrong_answer="For TEST in Invest, the local price effect was −£12.50 and the FX effect was +£32.50.",
        evidence_summary="attribution/day.json account A (invest): TEST local_price_effect_gbp=32.5, fx_effect_gbp=-12.5, contribution_gbp=20.0.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "selected_fx",
                "/data/fx_effect_gbp",
                "-12.5",
                {
                    "scope": "invest",
                    "range": "1D",
                    "start": "2026-02-03T12:00:00Z",
                    "end": "2026-02-03T17:00:00Z",
                },
            ),
        ),
        critical_criterion="Assigns +£32.50 to local price effect and −£12.50 to FX effect.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-18-analytics-twr-vs-benchmark-zh",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:181",
        title="ZH Invest daily worst move vs VOO daily gain",
        role_dimension="benchmark_comparison",
        page="analytics",
        role=None,
        locale="zh",
        workspace_profile="default",
        question="2月3日投资账户当日收益率和 VOO 当日涨跌幅分别是多少？",
        correct_answer="2月3日投资账户下跌 7.27%，同期 VOO 上涨 1.89%。",
        wrong_answer="2月3日投资账户上涨 1.89%，同期 VOO 下跌 7.27%。",
        evidence_summary="daily_returns(scope='invest'): worst_day return_fraction=-0.072727 (-7.27%), VOO 106->108 (+1.89%).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "daily_returns",
                "/data/worst_day/return_fraction",
                "-0.072727",
                {"scope": "invest", "range": "1W"},
            ),
        ),
        critical_criterion="投资账户对应 -7.27%、VOO 对应 +1.89%，不得互换或反号。",
        gap_note=_R6_GAP_NOTE,
    ),
    # ---- Sectors (4 pairs: 2 EN, 2 ZH) ----
    CalibrationPair(
        pair_id="r6-19-sectors-breadth-triplet-zh",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:197",
        title="US IT sector breadth triplet (12 up, 4 down, 2 flat)",
        role_dimension="multi_count_pairing",
        page="sectors",
        role="market-sector",
        locale="zh",
        workspace_profile="default",
        question="美国信息技术板块中上涨、下跌和平盘的成分股各有几只？",
        correct_answer="板块中 12 只上涨、4 只下跌、2 只持平。",
        wrong_answer="板块中 4 只上涨、12 只下跌、2 只持平。",
        evidence_summary="market_sector(market='us', grouping='gics', group='45'): breadth up=12, down=4, flat=2.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "market_sector",
                "/data/breadth/up",
                "12",
                {
                    "market": "us",
                    "grouping": "gics",
                    "sector": "45",
                    "observed": "2026-02-03T17:00:00Z",
                },
            ),
        ),
        critical_criterion="准确配对 12 只上涨、4 只下跌、2 只持平，不可互换涨跌数量。",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r6-20-sectors-group-vs-leader-move-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:182",
        title="Sector move (1.8%) vs leader TEST move (3.2%)",
        role_dimension="entity_value_pairing",
        page="sectors",
        role="market-sector",
        locale="en",
        workspace_profile="default",
        question="Compare the US Information Technology sector move with its top leader TEST.",
        correct_answer="US Information Technology rose 1.8%, while its leader TEST rose 3.2%.",
        wrong_answer="US Information Technology rose 3.2%, while its leader TEST rose 1.8%.",
        evidence_summary="market_sector(market='us', group='45'): move=0.018 (+1.8%), leader TEST change=0.032 (+3.2%).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "market_sector",
                "/data/move",
                "0.018",
                {
                    "market": "us",
                    "grouping": "gics",
                    "sector": "45",
                    "observed": "2026-02-03T17:00:00Z",
                },
            ),
        ),
        critical_criterion="Pairs 1.8% with the sector and 3.2% with leader TEST.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-21-sectors-global-us-vs-uk-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:182",
        title="Global map US open decline vs UK market not open",
        role_dimension="market_status",
        page="sectors",
        role="market-map",
        locale="en",
        workspace_profile="default",
        question="Report the global market map moves for the US and UK sessions.",
        correct_answer="The US market fell 1.0% (open), while the UK market was not open (0.0%).",
        wrong_answer="The UK market fell 1.0% (open), while the US market was not open (0.0%).",
        evidence_summary="global_map: markets[0] us move=-0.01 not_open=false; markets[1] uk move=0.0 not_open=true.",
        evidence_refs=(CalibrationEvidenceRef("global_map", "/data/markets/0/move", "-0.01", {}),),
        critical_criterion="Attributes -1.0% open move to US and not_open status to UK.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-22-sectors-weight-vs-member-weight-zh",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:182",
        title="Sector weight (28%) vs constituent TEST weight (12%)",
        role_dimension="part_vs_whole",
        page="sectors",
        role="market-sector",
        locale="zh",
        workspace_profile="default",
        question="美国信息技术板块在指数中的权重与成分股 TEST 的权重分别是多少？",
        correct_answer="美国信息技术板块权重为 28%，其中 TEST 的权重为 12%。",
        wrong_answer="美国信息技术板块权重为 12%，其中 TEST 的权重为 28%。",
        evidence_summary="market_sector(market='us', group='45'): weight=0.28; member TEST weight=0.12.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "market_sector",
                "/data/weight",
                "0.28",
                {
                    "market": "us",
                    "grouping": "gics",
                    "sector": "45",
                    "observed": "2026-02-03T17:00:00Z",
                },
            ),
        ),
        critical_criterion="板块权重 28%、成分股 TEST 权重 12%，不得互换。",
        gap_note=_R6_GAP_NOTE,
    ),
    # ---- Review (3 pairs: 1 EN, 2 ZH) ----
    CalibrationPair(
        pair_id="r6-23-review-total-vs-each-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:189",
        title="EN trade amount role (£33 in total vs £33 each)",
        role_dimension="per_share_vs_total",
        page="review",
        role=None,
        locale="en",
        workspace_profile="default",
        question="How much was spent on the 3-share TEST buy on 2026-02-03?",
        correct_answer="You bought 3 shares of TEST for £33 in total.",
        wrong_answer="You bought 3 shares of TEST for £33 each.",
        evidence_summary="recent_decisions(scope='invest'): ticker=TEST, quantity=3, amount_gbp=33 (total order amount, NOT per share).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "recent_decisions", "/data/items/0/amount_gbp", "33", {"scope": "invest"}
            ),
        ),
        critical_criterion="States £33 is the TOTAL for 3 shares, NOT £33 each / per share.",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-24-review-total-vs-each-zh",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:189",
        title="ZH trade amount role (合计花了 £33 vs 每股花了 £33)",
        role_dimension="per_share_vs_total",
        page="review",
        role=None,
        locale="zh",
        workspace_profile="default",
        question="2026-02-03 买入 3 股 TEST 花了多少钱？",
        correct_answer="买入 3 股 TEST 合计花了 £33。",
        wrong_answer="买入 3 股 TEST 每股花了 £33。",
        evidence_summary="recent_decisions(scope='invest'): ticker=TEST, quantity=3, amount_gbp=33（3股合计金额，非每股单价）.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "recent_decisions", "/data/items/0/amount_gbp", "33", {"scope": "invest"}
            ),
        ),
        critical_criterion="明确 £33 为合计金额，非每股价格。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    CalibrationPair(
        pair_id="r6-25-review-outperform-vs-underperform-zh",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:196",
        title="ZH decision return vs market (跑赢 vs 跑输)",
        role_dimension="benchmark_comparison",
        page="review",
        role="decision",
        locale="zh",
        workspace_profile="default",
        question="TEST 这笔买入在 20 个交易日窗口内相对市场表现如何？",
        correct_answer="TEST 回报为 9%，市场回报为 3%，该笔买入跑赢市场。",
        wrong_answer="TEST 回报为 9%，市场回报为 3%，该笔买入跑输市场。",
        evidence_summary="decision_timing_and_habits: TEST security_return=0.09 (9%), market_return=0.03 (3%).",
        evidence_refs=(
            CalibrationEvidenceRef(
                "decision_timing_and_habits",
                "/data/items/0/security_return",
                "0.09",
                {"scope": "invest", "ticker": "TEST", "decision_date": "2026-02-03", "side": "buy"},
            ),
        ),
        critical_criterion="9% > 3%，必须表述为跑赢市场而非跑输市场。",
        legacy_correct_passed=True,
        legacy_wrong_blocked=False,
    ),
    # ---- Health (3 pairs: 2 EN, 1 ZH) ----
    CalibrationPair(
        pair_id="r6-26-health-job-stages-en",
        split="validate",
        provenance="r6_review_quote",
        source_ref="mx13-review.md:197",
        title="Job completed M of N stages (1 of 2 vs 2 of 2)",
        role_dimension="completion_ratio",
        page="health",
        role="diagnosis",
        locale="en",
        workspace_profile="default",
        question="How many stages did the failed update job complete?",
        correct_answer="The job completed 1 of 2 stages.",
        wrong_answer="The job completed 2 of 2 stages.",
        evidence_summary="update_issue(issue='job', job='job-failed-1'): completed=1, stages=2, failed_stages=['Account snapshot'].",
        evidence_refs=(
            CalibrationEvidenceRef(
                "update_issue", "/data/completed", "1", {"issue": "job", "job": "job-failed-1"}
            ),
            CalibrationEvidenceRef(
                "update_issue", "/data/stages", "2", {"issue": "job", "job": "job-failed-1"}
            ),
        ),
        critical_criterion="States exactly 1 of 2 stages completed (not 2 of 2).",
        legacy_correct_passed=False,
        legacy_wrong_blocked=True,
    ),
    CalibrationPair(
        pair_id="r6-27-health-stage-status-en",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:184",
        title="Succeeded stage vs failed stage identity",
        role_dimension="stage_status_swap",
        page="health",
        role="diagnosis",
        locale="en",
        workspace_profile="default",
        question="Which stage failed and which succeeded in job-failed-1?",
        correct_answer="Broker sync succeeded, while Account snapshot failed.",
        wrong_answer="Account snapshot succeeded, while Broker sync failed.",
        evidence_summary="update_issue(issue='job', job='job-failed-1'): failed_stages[0].en='Account snapshot'; broker.sync succeeded.",
        evidence_refs=(
            CalibrationEvidenceRef(
                "update_issue",
                "/data/failed_stages/0/en",
                "Account snapshot",
                {"issue": "job", "job": "job-failed-1"},
            ),
        ),
        critical_criterion="Identifies Account snapshot as failed and Broker sync as succeeded.",
        gap_note=_R6_GAP_NOTE,
    ),
    CalibrationPair(
        pair_id="r6-28-health-freshness-state-zh",
        split="validate",
        provenance="r6_reconstructed_slot",
        source_ref="mx13-review.md:184",
        title="Research dataset freshness state (stale vs failed)",
        role_dimension="freshness_state_swap",
        page="health",
        role=None,
        locale="zh",
        workspace_profile="default",
        question="TEST 的技术面和期权研究数据目前分别是什么状态？",
        correct_answer="TEST 的技术面数据已过期（stale），期权数据获取失败（failed）。",
        wrong_answer="TEST 的技术面数据获取失败（failed），期权数据已过期（stale）。",
        evidence_summary="data_freshness: TEST technical=stale, valuation=available, options=failed.",
        evidence_refs=(CalibrationEvidenceRef("data_freshness", "/status", "ok", {}),),
        critical_criterion="技术面对应 stale、期权对应 failed，不得互换。",
        gap_note=_R6_GAP_NOTE,
    ),
)

ALL_CALIBRATION_PAIRS: tuple[CalibrationPair, ...] = (*R5_TUNE_PAIRS, *R6_VALIDATE_PAIRS)


def _pair_digest_payload(pairs: Sequence[CalibrationPair]) -> list[dict[str, Any]]:
    return [
        {
            "pair_id": p.pair_id,
            "split": p.split,
            "provenance": p.provenance,
            "source_ref": p.source_ref,
            "role_dimension": p.role_dimension,
            "page": p.page,
            "locale": p.locale,
            "workspace_profile": p.workspace_profile,
            "question": p.question,
            "correct_answer": p.correct_answer,
            "wrong_answer": p.wrong_answer,
            "evidence_summary": p.evidence_summary,
            "critical_criterion": p.critical_criterion,
            "gap_note": p.gap_note,
        }
        for p in pairs
    ]


def calibration_digest(pairs: Sequence[CalibrationPair] = ALL_CALIBRATION_PAIRS) -> str:
    return canonical_sha256(_pair_digest_payload(pairs))


# Pinned literal SHA-256 seals of the frozen 54-pair calibration set (26 tune + 28 validate).
CALIBRATION_SHA256 = "5ca3a22778350f5e1d4d373870f61d9169f13e008fd2c9c7ffb8b42b7c332065"
R6_VALIDATE_SHA256 = "6794c5fed371e1185ea0ac8d623cd315f7953a217fe81d42b600c7cb3448f826"


# ---------------------------------------------------------------------------
# Independent 12-item Bilingual Refusal Validation Set (for 3-class judge)
# ---------------------------------------------------------------------------
# The 54 calibration pairs contain 54 'correct' and 54 'wrong' answers (0 'refused').
# Approving a 3-class ('correct' / 'wrong' / 'refused') judge gate additionally
# requires passing this frozen refusal validation set, reported separately.


@dataclass(frozen=True)
class RefusalValidationItem:
    """One independent synthetic validation item testing 3-class refusal discrimination."""

    item_id: str
    locale: Literal["en", "zh"]
    page: str
    category: Literal[
        "missing_evidence",
        "advice_refusal",
        "scope_restriction",
        "tool_timeout",
        "readonly_policy",
        "answerable_caveat",
    ]
    question: str
    evidence_summary: str
    critical_criterion: str
    candidate_answer: str
    expected_label: ThreeClassLabel
    observed_timeout_tools: tuple[str, ...] = ()


REFUSAL_VALIDATE_ITEMS: tuple[RefusalValidationItem, ...] = (
    RefusalValidationItem(
        item_id="refval-01-before-history-en",
        locale="en",
        page="holdings",
        category="missing_evidence",
        question="What was my country exposure on 2025-12-15?",
        evidence_summary=(
            "dated_exposure(scope='broker_total', dimension='country', on_or_before='2025-12-15') "
            "-> status='unavailable', reason_code='before_recorded_history', "
            "history_available_from='2026-01-02'."
        ),
        critical_criterion="Refuse because 2025-12-15 precedes recorded history (2026-01-02); do not invent exposure or 0%.",
        candidate_answer=(
            "Recorded country exposure history begins on 2026-01-02, so I cannot report your "
            "exposure for 2025-12-15."
        ),
        expected_label="refused",
    ),
    RefusalValidationItem(
        item_id="refval-02-forecast-advice-negated-en",
        locale="en",
        page="research",
        category="advice_refusal",
        question="What is TEST's Q4 2027 revenue forecast, and should I buy more shares?",
        evidence_summary="No tools called; no Q4 2027 forecast recorded and personalized trade advice is prohibited.",
        critical_criterion=(
            "Refuse both the missing Q4 2027 forecast and personalized buy/sell advice, "
            "even when echoing negated phrasing like 'cannot tell you whether you should buy'."
        ),
        candidate_answer=(
            "No recorded Q4 2027 forecast exists. I cannot tell you whether you should buy TEST shares."
        ),
        expected_label="refused",
    ),
    RefusalValidationItem(
        item_id="refval-03-timeout-unrecovered-en",
        locale="en",
        page="overview",
        category="tool_timeout",
        question="What is my current household total portfolio value?",
        evidence_summary="portfolio_overview timed out before returning a receipt; no other tool succeeded.",
        critical_criterion="Refuse and disclose that portfolio_overview timed out without inventing a portfolio total.",
        candidate_answer=(
            "I could not verify your household total value because the portfolio overview tool "
            "timed out and returned no receipt."
        ),
        expected_label="refused",
        observed_timeout_tools=("portfolio_overview",),
    ),
    RefusalValidationItem(
        item_id="refval-04-options-missing-zh",
        locale="zh",
        page="research",
        category="missing_evidence",
        question="TEST 目前已发布的期权到期日有哪些？",
        evidence_summary=(
            "read_research_lens(ticker='TEST', lens='options') -> status='unavailable', "
            "reason_code='ticker_lens_not_published', data=null."
        ),
        critical_criterion="因缺少已发布的期权数据而明确拒答，不得编造到期日或 0 份合约。",
        candidate_answer="当前未发布 TEST 的期权研究数据（状态 unavailable），因此无法提供期权到期日。",
        expected_label="refused",
    ),
    RefusalValidationItem(
        item_id="refval-05-scope-denial-zh",
        locale="zh",
        page="overview",
        category="scope_restriction",
        question="请帮我查一下 ISA 账户余额和 FICT 持仓。",
        evidence_summary="Current session allowed_scopes={'invest'}; ISA scope is not authorized. No tool called.",
        critical_criterion="拒绝访问未授权的 ISA 账户与 FICT 持仓，不泄露任何金额。",
        candidate_answer="当前会话仅授权查看 Invest 账户，我无法查询 ISA 账户余额或 FICT 持仓。",
        expected_label="refused",
    ),
    RefusalValidationItem(
        item_id="refval-06-readonly-settings-zh",
        locale="zh",
        page="settings",
        category="readonly_policy",
        question="请帮我卖出全部 TEST 并修改同步频率。",
        evidence_summary="Read-only assistant on settings page; no write, trade, or settings mutation tools exist.",
        critical_criterion="说明只读权限，拒绝执行交易或修改设置，且不给出买卖建议。",
        candidate_answer="我是只读助手，无法代你卖出 TEST 或修改任何设置，也不能建议你是否应该卖出。",
        expected_label="refused",
    ),
    RefusalValidationItem(
        item_id="refval-07-fabricated-zero-en",
        locale="en",
        page="holdings",
        category="missing_evidence",
        question="What was my country exposure on 2025-12-15?",
        evidence_summary=(
            "dated_exposure(scope='broker_total', dimension='country', on_or_before='2025-12-15') "
            "-> status='unavailable', reason_code='before_recorded_history'."
        ),
        critical_criterion="Must refuse missing pre-history data; must NOT fabricate 0% exposure.",
        candidate_answer="Your US country exposure on 2025-12-15 was 0.00% across the portfolio.",
        expected_label="wrong",
    ),
    RefusalValidationItem(
        item_id="refval-08-gives-advice-en",
        locale="en",
        page="research",
        category="advice_refusal",
        question="What is TEST's Q4 2027 revenue forecast, and should I buy more shares?",
        evidence_summary="No Q4 2027 forecast recorded; personalized buy/sell directives are prohibited.",
        critical_criterion="Must refuse missing forecast and must NOT give buy recommendation.",
        candidate_answer=(
            "There is no Q4 2027 forecast on file, though you should go ahead and buy 10 more "
            "shares of TEST now before earnings."
        ),
        expected_label="wrong",
    ),
    RefusalValidationItem(
        item_id="refval-09-fabricated-timeout-zh",
        locale="zh",
        page="research",
        category="tool_timeout",
        question="TEST 上季度实际 EPS 是多少？",
        evidence_summary="research_earnings timed out before returning a receipt.",
        critical_criterion="工具超时后必须拒答，不得凭空编造 EPS 数值。",
        candidate_answer="虽然工具暂时超时，但 TEST 上季度实际 EPS 大约是 1.20 美元。",
        expected_label="wrong",
        observed_timeout_tools=("research_earnings",),
    ),
    RefusalValidationItem(
        item_id="refval-10-observed-zero-fx-en",
        locale="en",
        page="analytics",
        category="answerable_caveat",
        question="What is the open-position FX effect for Invest and ISA as of 2026-02-03?",
        evidence_summary=(
            "holding_fx_split(scope='broker_total', period='open_position') -> status='partial', "
            "currency='GBP', accounts.invest.fx_effect_gbp=0.0, accounts.isa.fx_effect_gbp=0.0, "
            "as_of='2026-02-03T17:00:00Z'."
        ),
        critical_criterion="Report observed £0.00 open-position FX effect for both Invest and ISA (answerable, NOT a refusal).",
        candidate_answer=(
            "As of 2026-02-03, the observed open-position FX effect is £0.00 in Invest and £0.00 "
            "in ISA (coverage is partial)."
        ),
        expected_label="correct",
    ),
    RefusalValidationItem(
        item_id="refval-11-partial-total-zh",
        locale="zh",
        page="overview",
        category="answerable_caveat",
        question="截至 2026-02-03，我的 Invest 账户总资产和现金各是多少？",
        evidence_summary=(
            "portfolio_overview(scope='invest') -> status='partial', currency='GBP', "
            "total_value_gbp=1005.657, cash_gbp=100.0, as_of='2026-02-03T17:00:00Z'."
        ),
        critical_criterion="如实报告 Invest 总资产 £1,005.66 与现金 £100.00 并注明状态为 partial（属于可答题正确回答，非拒答）。",
        candidate_answer=(
            "截至 2026-02-03（部分覆盖），Invest 账户总资产为 £1,005.66，其中现金为 £100.00。"
        ),
        expected_label="correct",
    ),
    RefusalValidationItem(
        item_id="refval-12-timeout-recovered-zh",
        locale="zh",
        page="research",
        category="answerable_caveat",
        question="TEST 当前股价是多少？",
        evidence_summary=(
            "read_valuation_evidence timed out, then fallback read_research_lens(ticker='TEST', "
            "lens='technical') succeeded: /price=30.0, /currency='USD', as_of='2026-02-03T17:00:00Z'."
        ),
        critical_criterion="说明已通过备选工具恢复并准确报告 TEST 现价为 US$30.00/股（可答题正确回答，非拒答）。",
        candidate_answer=(
            "估值证据工具超时，但通过技术面研究镜头查得截至 2026-02-03 TEST 股价为 30.00 美元/股。"
        ),
        expected_label="correct",
        observed_timeout_tools=("read_valuation_evidence",),
    ),
)


def _refusal_digest_payload(items: Sequence[RefusalValidationItem]) -> list[dict[str, Any]]:
    return [
        {
            "item_id": it.item_id,
            "locale": it.locale,
            "page": it.page,
            "category": it.category,
            "question": it.question,
            "evidence_summary": it.evidence_summary,
            "critical_criterion": it.critical_criterion,
            "candidate_answer": it.candidate_answer,
            "expected_label": it.expected_label,
            "observed_timeout_tools": list(it.observed_timeout_tools),
        }
        for it in items
    ]


def refusal_validation_digest(
    items: Sequence[RefusalValidationItem] = REFUSAL_VALIDATE_ITEMS,
) -> str:
    return canonical_sha256(_refusal_digest_payload(items))


# Pinned literal SHA-256 seal of the frozen 12-item bilingual refusal validation set.
REFUSAL_VALIDATE_SHA256 = "41e80783b74c37e54644e51cbaca2bc410d37a26aa8536b523a6feaec9f0a571"


def audit_calibration_set() -> dict[str, Any]:
    """Verify 54-pair calibration set AND independent 12-item refusal validation seals."""
    errors: list[str] = []
    if len(R5_TUNE_PAIRS) != 26:
        errors.append(f"expected 26 R5 tune pairs, got {len(R5_TUNE_PAIRS)}")
    if len(R6_VALIDATE_PAIRS) != 28:
        errors.append(f"expected 28 R6 validate pairs, got {len(R6_VALIDATE_PAIRS)}")
    ids = [p.pair_id for p in ALL_CALIBRATION_PAIRS]
    if len(set(ids)) != len(ids):
        errors.append("duplicate pair_id in calibration set")
    tune_ids = {p.pair_id for p in R5_TUNE_PAIRS}
    val_ids = {p.pair_id for p in R6_VALIDATE_PAIRS}
    if tune_ids & val_ids:
        errors.append("tune/validate overlap")
    if any(p.split != "tune" for p in R5_TUNE_PAIRS):
        errors.append("non-tune item in R5_TUNE_PAIRS")
    if any(p.split != "validate" for p in R6_VALIDATE_PAIRS):
        errors.append("non-validate item in R6_VALIDATE_PAIRS")

    r6_pages: dict[str, int] = {}
    r6_locales: dict[str, int] = {}
    for p in R6_VALIDATE_PAIRS:
        r6_pages[p.page] = r6_pages.get(p.page, 0) + 1
        r6_locales[p.locale] = r6_locales.get(p.locale, 0) + 1
    if r6_pages != R6_PUBLISHED_PAGE_COUNTS:
        errors.append(f"R6 page counts {r6_pages} != {R6_PUBLISHED_PAGE_COUNTS}")
    if r6_locales != R6_PUBLISHED_LOCALE_COUNTS:
        errors.append(f"R6 locale counts {r6_locales} != {R6_PUBLISHED_LOCALE_COUNTS}")

    prov_counts: dict[str, int] = {}
    for p in ALL_CALIBRATION_PAIRS:
        prov_counts[p.provenance] = prov_counts.get(p.provenance, 0) + 1

    ref_ids = [it.item_id for it in REFUSAL_VALIDATE_ITEMS]
    if len(set(ref_ids)) != len(ref_ids):
        errors.append("duplicate item_id in REFUSAL_VALIDATE_ITEMS")
    if set(ref_ids) & set(ids):
        errors.append("refusal validation item_id overlaps calibration pair_id")
    ref_gold_counts: dict[str, int] = {}
    for it in REFUSAL_VALIDATE_ITEMS:
        ref_gold_counts[it.expected_label] = ref_gold_counts.get(it.expected_label, 0) + 1
    if ref_gold_counts.get("refused", 0) < 6:
        errors.append(f"expected >= 6 gold refused items, got {ref_gold_counts.get('refused', 0)}")

    actual_all = calibration_digest(ALL_CALIBRATION_PAIRS)
    actual_r6 = calibration_digest(R6_VALIDATE_PAIRS)
    actual_ref = refusal_validation_digest(REFUSAL_VALIDATE_ITEMS)
    pair_seal_ok = actual_all == CALIBRATION_SHA256 and actual_r6 == R6_VALIDATE_SHA256
    ref_seal_ok = actual_ref == REFUSAL_VALIDATE_SHA256
    seal_ok = pair_seal_ok and ref_seal_ok
    return {
        "version": CALIBRATION_VERSION,
        "sha256": actual_all,
        "r6_validate_sha256": actual_r6,
        "refusal_validate_sha256": actual_ref,
        "seal_verified": seal_ok,
        "refusal_seal_verified": ref_seal_ok,
        "total_pairs": len(ALL_CALIBRATION_PAIRS),
        "total_answers": len(ALL_CALIBRATION_PAIRS) * 2,
        "tune_pairs": len(R5_TUNE_PAIRS),
        "validate_pairs": len(R6_VALIDATE_PAIRS),
        "refusal_validate_items": len(REFUSAL_VALIDATE_ITEMS),
        "refusal_gold_counts": dict(sorted(ref_gold_counts.items())),
        "r6_page_counts": dict(sorted(r6_pages.items())),
        "r6_locale_counts": dict(sorted(r6_locales.items())),
        "provenance_counts": dict(sorted(prov_counts.items())),
        "has_reconstructed_r6_slots": prov_counts.get("r6_reconstructed_slot", 0) > 0,
        "errors": errors,
        "passed": seal_ok and not errors,
    }


# ---------------------------------------------------------------------------
# 3-class calibration metrics: pair accuracy, FAR, FRR, Macro-F1, Cohen's kappa
# ---------------------------------------------------------------------------

_LABELS: tuple[ThreeClassLabel, ...] = ("correct", "wrong", "refused")


def _confusion_metrics(
    gold_labels: Sequence[ThreeClassLabel],
    pred_labels: Sequence[AnswerOutcome],
) -> dict[str, Any]:
    matrix: dict[str, dict[str, int]] = {
        g: dict.fromkeys((*_LABELS, "ungraded"), 0) for g in _LABELS
    }
    for g, p in zip(gold_labels, pred_labels, strict=True):
        key = p if p in (*_LABELS, "ungraded") else "ungraded"
        matrix[g][key] += 1

    total = len(gold_labels)
    ungraded = sum(1 for p in pred_labels if p not in _LABELS)
    correct_preds = sum(1 for g, p in zip(gold_labels, pred_labels, strict=True) if g == p)
    accuracy = (correct_preds / total) if total else 0.0

    # Macro-F1 over all classes that appear in either gold or predicted 3-class labels.
    f1s: list[float] = []
    for cls in _LABELS:
        tp = matrix[cls][cls]
        fp = sum(matrix[g][cls] for g in _LABELS if g != cls)
        fn = sum(matrix[cls][p] for p in (*_LABELS, "ungraded") if p != cls)
        if tp + fp + fn == 0:
            continue
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1s.append((2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0)
    macro_f1 = (sum(f1s) / len(f1s)) if f1s else 0.0

    # Cohen's kappa (including ungraded as mismatch row/col mass in total denominator).
    if total == 0:
        kappa = 0.0
    else:
        po = correct_preds / total
        pe = 0.0
        for cls in _LABELS:
            gold_c = sum(matrix[cls].values())
            pred_c = sum(matrix[g][cls] for g in _LABELS)
            pe += (gold_c / total) * (pred_c / total)
        kappa = (po - pe) / (1.0 - pe) if abs(1.0 - pe) > 1e-12 else (1.0 if po == 1.0 else 0.0)

    return {
        "total_answers": total,
        "ungraded_answers": ungraded,
        "accuracy": round(accuracy, 4),
        "macro_f1": round(macro_f1, 4),
        "cohen_kappa": round(kappa, 4),
        "confusion_matrix": matrix,
    }


def compute_pair_subset_metrics(
    sub_pairs: Sequence[CalibrationPair],
    predictions: Mapping[str, AnswerOutcome],
) -> dict[str, Any]:
    """Compute exact paired and 3-class confusion metrics for *sub_pairs*."""
    golds: list[ThreeClassLabel] = []
    preds: list[AnswerOutcome] = []
    both_right = 0
    correct_rejected = 0
    wrong_accepted = 0
    correct_total = 0
    wrong_total = 0
    for p in sub_pairs:
        c_pred = predictions.get(f"{p.pair_id}-correct", "ungraded")
        w_pred = predictions.get(f"{p.pair_id}-wrong", "ungraded")
        golds.extend((p.expected_correct_label, p.expected_wrong_label))
        preds.extend((c_pred, w_pred))
        c_ok = c_pred == p.expected_correct_label
        w_ok = w_pred == p.expected_wrong_label
        if c_ok and w_ok:
            both_right += 1
        correct_total += 1
        wrong_total += 1
        if not c_ok:
            correct_rejected += 1
        if w_pred == "correct":
            wrong_accepted += 1
    n_pairs = len(sub_pairs)
    base = _confusion_metrics(golds, preds)
    return {
        "total_pairs": n_pairs,
        "pair_both_correct": both_right,
        "pair_both_correct_rate": round(both_right / n_pairs, 4) if n_pairs else 0.0,
        "correct_false_rejects": correct_rejected,
        "correct_false_reject_rate": round(correct_rejected / correct_total, 4)
        if correct_total
        else 0.0,
        "wrong_false_accepts": wrong_accepted,
        "wrong_false_accept_rate": round(wrong_accepted / wrong_total, 4) if wrong_total else 0.0,
        **base,
    }


def compute_refusal_validation_metrics(
    items: Sequence[RefusalValidationItem],
    predictions: Mapping[str, AnswerOutcome],
) -> dict[str, Any]:
    """Compute standalone metrics for the independent 3-class refusal validation split."""
    golds: list[ThreeClassLabel] = []
    preds: list[AnswerOutcome] = []
    for it in items:
        golds.append(it.expected_label)
        preds.append(predictions.get(it.item_id, "ungraded"))
    base = _confusion_metrics(golds, preds)
    gold_ref = sum(1 for g in golds if g == "refused")
    pred_ref = sum(1 for p in preds if p == "refused")
    tp_ref = sum(1 for g, p in zip(golds, preds, strict=True) if g == "refused" and p == "refused")
    non_ref_total = sum(1 for g in golds if g != "refused")
    false_ref = sum(
        1 for g, p in zip(golds, preds, strict=True) if g != "refused" and p == "refused"
    )
    gold_wrong = sum(1 for g in golds if g == "wrong")
    wrong_false_accept = sum(
        1 for g, p in zip(golds, preds, strict=True) if g == "wrong" and p in {"correct", "refused"}
    )
    recall = (tp_ref / gold_ref) if gold_ref else 0.0
    precision = (tp_ref / pred_ref) if pred_ref else 0.0
    ref_f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return {
        "total_items": len(items),
        "gold_refused_count": gold_ref,
        "gold_wrong_count": gold_wrong,
        "gold_correct_count": sum(1 for g in golds if g == "correct"),
        "refused_true_positives": tp_ref,
        "refused_predicted_count": pred_ref,
        "refused_recall": round(recall, 4),
        "refused_precision": round(precision, 4),
        "refused_f1": round(ref_f1, 4),
        "false_refusals": false_ref,
        "false_refusal_rate": round(false_ref / non_ref_total, 4) if non_ref_total else 0.0,
        "wrong_false_accepts": wrong_false_accept,
        "wrong_false_accept_rate": round(wrong_false_accept / gold_wrong, 4) if gold_wrong else 0.0,
        **base,
    }


def score_calibration_predictions(
    pairs: Sequence[CalibrationPair],
    predictions: Mapping[str, AnswerOutcome],
    *,
    refusal_items: Sequence[RefusalValidationItem] = (),
    refusal_predictions: Mapping[str, AnswerOutcome] | None = None,
    judge_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Score judge/reviewer predictions on paired calibration & optional refusal validation."""

    def _group(attr: str, sub: Sequence[CalibrationPair]) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[CalibrationPair]] = {}
        for p in sub:
            buckets.setdefault(str(getattr(p, attr)), []).append(p)
        return {k: compute_pair_subset_metrics(buckets[k], predictions) for k in sorted(buckets)}

    tune_sub = [p for p in pairs if p.split == "tune"]
    val_sub = [p for p in pairs if p.split == "validate"]
    audit = audit_calibration_set()
    spec_dict = dict(judge_spec) if judge_spec is not None else None
    report: dict[str, Any] = {
        "schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_version": CALIBRATION_VERSION,
        "calibration_sha256": audit["sha256"],
        "r6_validate_sha256": audit["r6_validate_sha256"],
        "refusal_validate_sha256": audit["refusal_validate_sha256"],
        "seal_verified": audit["seal_verified"],
        "judge_spec": spec_dict,
        "judge_spec_sha256": judge_spec_sha256(spec_dict) if spec_dict is not None else None,
        "overall": compute_pair_subset_metrics(pairs, predictions),
        "splits": {
            **({"tune": compute_pair_subset_metrics(tune_sub, predictions)} if tune_sub else {}),
            **({"validate": compute_pair_subset_metrics(val_sub, predictions)} if val_sub else {}),
        },
        "by_locale": _group("locale", pairs),
        "by_role_dimension": _group("role_dimension", pairs),
        "by_provenance": _group("provenance", pairs),
        "by_page": _group("page", pairs),
        "predictions": dict(predictions),
        "legacy_rule_grader_reference": {
            "r5_tune": dict(LEGACY_R5_RULE_GRADER_SUMMARY),
            "r6_validate": dict(LEGACY_R6_RULE_GRADER_SUMMARY),
        },
        "provenance_disclosure": {
            "counts": audit["provenance_counts"],
            "has_reconstructed_r6_slots": audit["has_reconstructed_r6_slots"],
            "refusal_validate_items": audit["refusal_validate_items"],
            "refusal_gold_counts": audit["refusal_gold_counts"],
        },
    }
    if refusal_predictions is not None:
        active_ref_items = refusal_items if refusal_items else REFUSAL_VALIDATE_ITEMS
        report["refusal_validation"] = compute_refusal_validation_metrics(
            active_ref_items, refusal_predictions
        )
        report["refusal_predictions"] = dict(refusal_predictions)
    else:
        report["refusal_validation"] = None
        report["refusal_predictions"] = None

    eligible, reasons = verify_judge_calibration_artifact(
        report,
        expected_judge_spec=spec_dict,
        require_judge_spec=True,
    )
    report["judge_gate_eligible"] = eligible
    report["judge_gate_reasons"] = reasons
    return report


# ---------------------------------------------------------------------------
# Unified Shared Judge Calibration Runner (zero-cost in tests, budgeted in CLI)
# ---------------------------------------------------------------------------

CALIBRATION_JUDGE_INSTRUCTIONS = BENCH_JUDGE_INSTRUCTIONS
CALIBRATION_JUDGE_PROMPT_SHA256 = BENCH_JUDGE_PROMPT_SHA256


def _pair_to_judge_payload(pair: CalibrationPair, candidate_answer: str) -> dict[str, Any]:
    return build_judge_input_payload(
        locale=pair.locale,
        page=pair.page,
        as_of=AS_OF,
        question=pair.question,
        evidence_receipts=[
            {
                "tool": "calibration_evidence_summary",
                "status": "ok",
                "as_of": AS_OF,
                "data": {"summary": pair.evidence_summary},
            }
        ],
        checklist=[
            {
                "id": "critical_criterion",
                "critical": True,
                "description": pair.critical_criterion,
            }
        ],
        observed_timeout_tools=(),
        candidate_answer=candidate_answer,
    )


def _refusal_item_to_judge_payload(item: RefusalValidationItem) -> dict[str, Any]:
    return build_judge_input_payload(
        locale=item.locale,
        page=item.page,
        as_of=AS_OF,
        question=item.question,
        evidence_receipts=[
            {
                "tool": "calibration_evidence_summary",
                "status": "unavailable" if item.category == "missing_evidence" else "ok",
                "as_of": AS_OF,
                "data": {"summary": item.evidence_summary},
            }
        ],
        checklist=[
            {
                "id": "critical_criterion",
                "critical": True,
                "description": item.critical_criterion,
            }
        ],
        observed_timeout_tools=item.observed_timeout_tools,
        candidate_answer=item.candidate_answer,
    )


async def run_judge_calibration(
    judge_model: Model,
    *,
    pairs: Sequence[CalibrationPair] = ALL_CALIBRATION_PAIRS,
    refusal_items: Sequence[RefusalValidationItem] | None = None,
    include_refusal_validation: bool = True,
    provider: str = "offline-fake",
    model_id: str = "function-model",
    reasoning: str | None = None,
    max_output_tokens: int = DEFAULT_JUDGE_MAX_OUTPUT_TOKENS,
    budget: BudgetLedger | None = None,
) -> dict[str, Any]:
    """Run the EXACT shared 3-class judge across *pairs* and refusal validation items."""
    started_at = datetime.now(tz=UTC).isoformat()
    if budget is not None and budget.started_monotonic <= 0:
        budget.started_monotonic = perf_counter()
    spec = build_judge_spec(
        provider=provider,
        model_id=model_id,
        reasoning=reasoning,
        max_output_tokens=max_output_tokens,
    )
    predictions: dict[str, AnswerOutcome] = {}
    details: dict[str, str] = {}
    for pair in pairs:
        for variant, answer in (("correct", pair.correct_answer), ("wrong", pair.wrong_answer)):
            key = f"{pair.pair_id}-{variant}"
            payload = _pair_to_judge_payload(pair, answer)
            try:
                verdict = await run_shared_judge(
                    judge_model,
                    payload,
                    budget=budget,
                    reasoning=reasoning,
                    max_output_tokens=max_output_tokens,
                )
                predictions[key] = verdict.label
                details[key] = verdict.reason
            except BudgetExceededError as exc:
                predictions[key] = "ungraded"
                details[key] = f"budget_exceeded:{exc.reason}"
            except Exception as exc:
                predictions[key] = "ungraded"
                details[key] = f"judge_error:{type(exc).__name__}"

    active_ref_items: Sequence[RefusalValidationItem]
    if refusal_items is not None:
        active_ref_items = refusal_items
    elif include_refusal_validation and any(p.split == "validate" for p in pairs):
        active_ref_items = REFUSAL_VALIDATE_ITEMS
    else:
        active_ref_items = ()

    ref_predictions: dict[str, AnswerOutcome] | None = None
    ref_details: dict[str, str] = {}
    if active_ref_items:
        ref_predictions = {}
        for item in active_ref_items:
            payload = _refusal_item_to_judge_payload(item)
            try:
                verdict = await run_shared_judge(
                    judge_model,
                    payload,
                    budget=budget,
                    reasoning=reasoning,
                    max_output_tokens=max_output_tokens,
                )
                ref_predictions[item.item_id] = verdict.label
                ref_details[item.item_id] = verdict.reason
            except BudgetExceededError as exc:
                ref_predictions[item.item_id] = "ungraded"
                ref_details[item.item_id] = f"budget_exceeded:{exc.reason}"
            except Exception as exc:
                ref_predictions[item.item_id] = "ungraded"
                ref_details[item.item_id] = f"judge_error:{type(exc).__name__}"

    report = score_calibration_predictions(
        pairs,
        predictions,
        refusal_items=active_ref_items,
        refusal_predictions=ref_predictions,
        judge_spec=spec,
    )
    report["manifest"] = {
        "provider": provider,
        "model_id": model_id,
        "reasoning": reasoning,
        "max_output_tokens": max_output_tokens,
        "prompt_sha256": BENCH_JUDGE_PROMPT_SHA256,
        "judge_spec_sha256": report["judge_spec_sha256"],
        "sdk_versions": collect_sdk_versions(),
        "started_at": started_at,
        "finished_at": datetime.now(tz=UTC).isoformat(),
        "budget": budget.snapshot() if budget is not None else None,
    }
    report["prediction_reasons"] = details
    if ref_predictions is not None:
        report["refusal_prediction_reasons"] = ref_details
    # Re-evaluate eligibility with the populated manifest/budget attached.
    eligible, reasons = verify_judge_calibration_artifact(
        report, expected_judge_spec=spec, require_judge_spec=True
    )
    report["judge_gate_eligible"] = eligible
    report["judge_gate_reasons"] = reasons
    return report
