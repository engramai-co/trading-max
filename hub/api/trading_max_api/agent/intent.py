"""The fixed intent surface and its mapping to published reads."""

from dataclasses import dataclass, field
from functools import cache
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_ai.messages import LoadCapabilityReturnPart, ToolReturnPart, UserPromptPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_ai.toolsets.function import FunctionToolsetTool

from .deps import AssistantDeps, bind_arguments, bind_page_defaults
from .diagnosis_role import LatestDiagnosisArgs
from .events import TimelineEventArgs
from .insights import DatedCategoryArgs
from .tools import (
    SCOPE_CODES,
    CategoryExposureArgs,
    Context,
    _arg_retry,
    _BoundedValidator,
    _tool_args_model,
    scope_allowed,
)

_JSON_OBJECT = TypeAdapter(dict[str, Any]).validator
SELECTED_CARD = "read_selected_card"
_ANTHROPIC_STRICT_INTENTS = {"read_portfolio", "read_performance"}


@dataclass(frozen=True)
class Branch:
    operation: str
    fixed: dict[str, Any] = field(default_factory=dict)
    hidden: tuple[str, ...] = ()
    model: type[BaseModel] | None = None


@dataclass(frozen=True)
class Intent:
    description: str
    branches: dict[str, Branch]
    selector: str | None = "view"
    flag: str | None = None


_RESEARCH_LENSES = (
    "overview",
    "fundamentals",
    "technical",
    "analyst",
    "valuation",
    "options",
    "ledger",
)
_INTENTS = {
    "read_portfolio": Intent(
        "Read balances (overview), sorted holdings, or one ticker (position).",
        {
            "overview": Branch("portfolio_overview"),
            "holdings": Branch("list_holdings"),
            "position": Branch("position_detail"),
        },
    ),
    "read_exposure": Intent(
        "Read look-through weights by dimension, date and category. Use include_benchmark for a current country or sector comparator.",
        {
            "current": Branch(
                "lookthrough_exposure", {"scope": "broker_total"}, model=CategoryExposureArgs
            ),
            "dated": Branch("dated_exposure", {"scope": "broker_total"}, model=DatedCategoryArgs),
            "benchmark": Branch(
                "exposure_benchmark",
                hidden=(
                    "entityId",
                    "citedBenchmark",
                    "citedBenchmarkAsOf",
                    "citedBenchmarkObservation",
                    "group",
                ),
            ),
        },
        selector=None,
        flag="include_benchmark",
    ),
    "read_performance": Intent(
        "period: P&L/TWR. benchmarks: vs index. fx_split: holdings/FX. Set benchmark on follow-ups.",
        {
            "period": Branch("period_performance"),
            "benchmarks": Branch("compare_benchmarks"),
            "daily": Branch("daily_returns"),
            "fx_split": Branch("holding_fx_split"),
        },
    ),
    "read_events": Intent(
        "Use calendar for schedules. kinds=['macro'] can omit scope. Timeline covers news and "
        "filings. own_trade only alongside external events. Trade facts use read_decisions.",
        {
            "calendar": Branch("upcoming_events"),
            "timeline": Branch("news_and_events", hidden=("market",), model=TimelineEventArgs),
        },
        selector="mode",
    ),
    "read_earnings": Intent(
        "Read latest reported EPS, its consensus and estimate changes. Omit limit and cursor for "
        "latest. Use include_history=true for earnings history and read_events for release dates.",
        {
            "latest": Branch("research_earnings"),
            "history": Branch(
                "read_research_lens", {"field": "earningsEvents"}, ("lens", "discover")
            ),
        },
        selector=None,
        flag="include_history",
    ),
    "read_security_research": Intent(
        "Use coverage for available lenses, profile for the business, or a named lens. Use "
        "valuation_inputs for cited inputs after resolving a requested listing, and "
        "read_earnings for EPS and consensus.",
        {
            "coverage": Branch(
                "read_research_lens", {"discover": True}, ("field", "lens", "cursor", "limit")
            ),
            "profile": Branch("company_profile"),
            **{
                lens: Branch("read_research_lens", {"lens": lens}, ("field", "discover"))
                for lens in _RESEARCH_LENSES
            },
            "valuation_inputs": Branch("read_valuation_evidence"),
        },
        selector="section",
    ),
    "read_price_moments": Intent(
        "Use moments for chart moves, headline for a dated story by reference, or since_trade for change since the last verified trade.",
        {
            "moments": Branch("price_key_moments"),
            "headline": Branch("research_headline"),
            "since_trade": Branch("research_position"),
        },
    ),
    "read_decisions": Intent(
        "Use recent for amounts, sides and dates. decision_date is exact, since is inclusive. "
        "Use timing for outcomes, habits for patterns.",
        {
            "recent": Branch("recent_decisions"),
            "timing": Branch("decision_timing_and_habits"),
            "habits": Branch("review_patterns"),
        },
    ),
    "read_market_board": Intent(
        "Use the observed board timestamp. Choose regions for market moves, sector for a group, or include_headline for its leader's story.",
        {
            "regions": Branch("global_map"),
            "sector": Branch("market_sector"),
            "headline": Branch("sector_headline"),
        },
        flag="include_headline",
    ),
    "read_data_status": Intent(
        "Read published freshness by domain. For stale or failed research datasets, use "
        "domain=research with ticker. Set issue/job only for domain=update: failed update "
        "jobs or issue=stale for snapshot publication age.",
        {
            name: Branch(
                "data_freshness", {"domain": name}, () if name == "research" else ("ticker",)
            )
            for name in ("portfolio", "history", "research", "decisions")
        }
        | {"update": Branch("update_issue", model=LatestDiagnosisArgs)},
        selector="domain",
    ),
}


def _property(schema: dict, value: dict) -> dict:
    if ref := value.get("$ref"):
        return _property(schema, schema["$defs"][ref.rsplit("/", 1)[-1]])
    return {
        key: (
            [_property(schema, item) for item in part]
            if key == "anyOf"
            else _property(schema, part)
            if key == "items"
            else part
        )
        for key, part in value.items()
        if key not in {"title", "default", "description", "pattern", "minLength"}
    }


@cache
def _schema(model: type[BaseModel]) -> dict:
    return model.model_json_schema()


def _alternatives(options: list[dict]) -> dict:
    flat, enums = [], []
    for option in options:
        for part in option.get("anyOf", [option]):
            if part.get("type") == "string" and ("enum" in part or "const" in part):
                enums.extend(part.get("enum", [part.get("const")]))
                continue
            if part not in flat:
                flat.append(part)
    if enums:
        flat.insert(0, _enum(dict.fromkeys(enums)))
    return flat[0] if len(flat) == 1 else {"anyOf": flat}


def _enum(values) -> dict:
    return {"type": "string", "enum": list(values)}


def _schema_choices(prop: dict) -> list:
    return [
        value
        for item in prop.get("anyOf", [prop])
        for value in item.get("enum", [item["const"]] if "const" in item else [])
    ]


@dataclass(frozen=True)
class PreparedBranch:
    tool: FunctionToolsetTool[AssistantDeps]
    model: type[BaseModel]
    fixed: dict[str, Any]
    properties: dict[str, Any]
    required: set[str]
    bound: dict[str, Any]

    @classmethod
    def prepare(cls, branch: Branch, tool, bound: dict) -> "PreparedBranch":
        model = branch.model or _tool_args_model(tool, branch.operation)
        schema = _schema(model)
        props = {
            key: _property(schema, value)
            for key, value in schema.get("properties", {}).items()
            if key not in branch.fixed and key not in branch.hidden and key not in bound
        }
        return cls(
            tool, model, branch.fixed, props, set(schema.get("required", ())) & props.keys(), bound
        )


@dataclass(kw_only=True)
class IntentTool(ToolsetTool[AssistantDeps]):
    branches: dict[str, PreparedBranch]


_RETURN_OPERATIONS = ("daily_returns", "compare_benchmarks")
_CROSS_FIELDS = {
    **dict.fromkeys(_RETURN_OPERATIONS, ("start", "end")),
    "decision_timing_and_habits": ("scope", "ticker", "decision_date", "side", "ordinal"),
    "price_key_moments": ("start", "end", "date"),
    "research_headline": ("date", "start", "end", "published_series_id", "index_id"),
    "update_issue": ("issue", "job"),
}


@dataclass(frozen=True)
class _IntentValidator:
    name: str
    spec: Intent
    branches: dict[str, PreparedBranch]
    deps: AssistantDeps
    selected: bool
    followup: bool = False

    @property
    def choices(self) -> list[str]:
        return [
            key for key in self.branches if self.name != "read_market_board" or key != "headline"
        ]

    def validate_json(self, value: str, **kwargs: Any) -> dict:
        return self._validate(_JSON_OBJECT.validate_json(value, **kwargs))

    def validate_python(self, value: Any, **kwargs: Any) -> dict:
        return self._validate(_JSON_OBJECT.validate_python(value, **kwargs))

    def _view(self, params: dict) -> str:
        selector, flag = self.spec.selector, self.spec.flag
        choices = self.choices
        choice = params.pop(selector, None) if selector else None
        enabled = params.pop(flag, None) if flag else None
        if enabled is not None and type(enabled) is not bool:
            raise _arg_retry("Use a boolean.", invalid=[flag], allowed={flag: [True, False]})
        if self.name == "read_earnings":
            if not enabled and type(limit := params.get("limit")) is int and limit == 1:
                params.pop("limit")
            return "history" if enabled else "latest"
        if self.name == "read_exposure":
            if not enabled:
                return "dated" if "on_or_before" in params else "current"
            if "on_or_before" in params:
                raise _arg_retry(
                    "The published benchmark matches the current allocation.",
                    invalid=["include_benchmark", "on_or_before"],
                    allowed={"include_benchmark": [False], "on_or_before": [None]},
                )
            return "benchmark"
        if self.name == "read_security_research" and choice is None and not self.followup:
            choice = (self.deps.page_bindings or {}).get("read_research_lens", {}).get(
                "lens"
            ) or "coverage"
        if self.selected and choice is None and len(choices) == 1:
            return choices[0]
        if choice not in choices:
            raise _arg_retry(
                f"Choose a {selector} for this read.",
                invalid=[selector],
                allowed={selector: choices},
            )
        if enabled:
            if choice != "sector":
                raise _arg_retry(
                    "A headline belongs to a sector leader.",
                    invalid=["include_headline"],
                    allowed={"include_headline": [False], "view": ["sector"]},
                )
            return "headline"
        return choice

    def _validate(self, raw: dict) -> dict:
        supplied = {key: val for key, val in raw.items() if val is not None}
        view = self._view(supplied)
        branch = self.branches[view]
        operation = branch.tool.tool_def.name
        bindings = self.deps.role_bindings
        if bindings is not None and operation not in bindings:
            raise _arg_retry("Use read_selected_card for a reading allowed on this card.")
        unknown = raw.keys() - {
            key for item in self.branches.values() for key in item.properties | item.bound
        }
        unknown -= {self.spec.selector, self.spec.flag}
        if unknown:
            raise _arg_retry("Use the defined tool fields.", unsupported=["unknown_field"])
        unexpected = sorted(supplied.keys() - branch.properties.keys() - branch.bound.keys())
        if unexpected:
            selector = self.spec.selector
            alternatives = [
                name
                for name in self.choices
                if set(unexpected) <= self.branches[name].properties.keys()
            ]
            allowed = {key: [None] for key in unexpected}
            if self.name == "read_data_status" and {"issue", "job"}.intersection(unexpected):
                raise _arg_retry(
                    "Keep the selected freshness domain and clear fields it does not use.",
                    invalid=unexpected,
                    allowed=allowed,
                )
            if selector and alternatives:
                allowed[selector] = alternatives
            if self.spec.flag and self.name == "read_earnings":
                allowed[self.spec.flag] = [True]
            raise _arg_retry(
                "Use the fields for the chosen view.", invalid=unexpected, allowed=allowed
            )
        if (
            self.name == "read_exposure"
            and view == "benchmark"
            and supplied.get("dimension") not in ("country", "sector")
        ):
            raise _arg_retry(
                "Choose a benchmark dimension.",
                invalid=["dimension"],
                allowed={"dimension": ["country", "sector"]},
            )
        if bindings is not None:
            supplied = bind_arguments(supplied | branch.fixed, bindings[operation], branch.model)
        else:
            defaults = (self.deps.page_bindings or {}).get(operation, {})
            defaults = {k: v for k, v in defaults.items() if k in branch.properties}
            if self.followup:
                for key in (
                    "scope",
                    "range",
                    "ticker",
                    "listing",
                    "start",
                    "end",
                    "benchmark",
                    "market",
                ):
                    defaults.pop(key, None)
                if operation in ("review_patterns", "decision_timing_and_habits"):
                    defaults.clear()
                    if "horizon" not in supplied:
                        raise _arg_retry(
                            "Repeat or change the review horizon for this follow-up, keeping the requested account and habit.",
                            invalid=["horizon"],
                            allowed={"horizon": _schema_choices(branch.properties["horizon"])},
                        )
                    if operation == "review_patterns" and "habit" not in raw:
                        raise _arg_retry(
                            "Specify the requested habit, or pass null for all habits.",
                            invalid=["habit"],
                            allowed={"habit": [*_schema_choices(branch.properties["habit"]), None]},
                        )
                if operation in _RETURN_OPERATIONS and not (
                    "range" in supplied or {"start", "end"} <= supplied.keys()
                ):
                    raise _arg_retry(
                        "Specify the requested range or both dates for this follow-up, keeping other filters.",
                        invalid=["range", "start", "end"],
                        allowed={"range": _schema_choices(branch.properties["range"])},
                    )
                if operation == "daily_returns" and "benchmark" not in supplied:
                    raise _arg_retry(
                        "Repeat or change the benchmark for this follow-up, keeping other filters.",
                        invalid=["benchmark"],
                        allowed={"benchmark": _schema_choices(branch.properties["benchmark"])},
                    )
            if operation in _RETURN_OPERATIONS:
                if supplied.keys() & {"start", "end", "range"}:
                    defaults.update(start=None, end=None, range="ALL")
                elif "start" in defaults:
                    defaults.setdefault("range", "ALL")
            if operation == "recent_decisions" and "decision_date" in supplied:
                defaults.pop("range", None)
            supplied, _ = bind_page_defaults(
                supplied,
                defaults,
                branch.model,
                page_meta=self.deps.page_binding_meta,
            )
            kinds = supplied.get("kinds")
            if (
                operation == "upcoming_events"
                and "scope" not in supplied
                and isinstance(kinds, list)
                and kinds
                and all(kind == "macro" for kind in kinds)
            ):
                allowed = self.deps.allowed_scopes
                for scope in dict.fromkeys(("broker_total", *SCOPE_CODES)):
                    if scope_allowed(scope, allowed):
                        supplied["scope"] = scope
                        break
        if operation in {"market_sector", "sector_headline"} and supplied.get("market") == "global":
            if operation == "sector_headline":
                raise _arg_retry(
                    "A headline requires a regional sector leader.",
                    invalid=["market", "include_headline"],
                    allowed={"include_headline": [False]},
                )
            if supplied.get("grouping") not in (None, "gics"):
                raise _arg_retry(
                    "The global sector board uses GICS.",
                    invalid=["grouping"],
                    allowed={"grouping": ["gics"]},
                )
        try:
            args = branch.model.model_validate(supplied | branch.fixed)
        except ValidationError as error:
            problem = error.errors(include_url=False, include_context=False)[0]
            if not problem["loc"] and operation in _CROSS_FIELDS:
                fields = _CROSS_FIELDS[operation]
                allowed = {
                    key: choices
                    for key in fields
                    if (choices := _schema_choices(branch.properties.get(key, {})))
                }
                if operation == "decision_timing_and_habits":
                    allowed["scope"] = ["invest", "isa"]
                if operation in _RETURN_OPERATIONS:
                    raise _arg_retry(
                        "Provide both dates in order or omit both to use the preset range.",
                        invalid=list(fields),
                        allowed={"start": [None], "end": [None]},
                    ) from None
                raise _arg_retry(problem["msg"], invalid=list(fields), allowed=allowed) from None
            if problem["loc"][:1] == ("kinds",):
                kinds = next(
                    p["items"]["enum"] for p in branch.properties["kinds"]["anyOf"] if "items" in p
                )
                raise _arg_retry(
                    "Choose event kinds for this mode.", invalid=["kinds"], allowed={"kinds": kinds}
                ) from None
            if (loc := problem["loc"]) and (
                choices := _schema_choices(branch.properties.get(loc[0], {}))
            ):
                raise _arg_retry(
                    "Choose a value for this view.", invalid=[loc[0]], allowed={loc[0]: choices}
                ) from None
            raise
        return {"args": args, "intent_view": view}


_PAGE_DEFAULT_FIELDS = {
    "scope",
    "range",
    "ticker",
    "listing",
    "published_series_id",
    "index_id",
    "benchmark",
    "start",
    "end",
    "horizon",
    "habit",
    "decision_date",
    "side",
    "ordinal",
}


def intent_tools(ctx: Context, registry, tools) -> dict[str, IntentTool]:
    bindings = ctx.deps.role_bindings if ctx.deps is not None else None
    seen_read = followup = False
    for message in getattr(ctx, "messages", ()):
        for part in message.parts:
            if isinstance(part, ToolReturnPart) and not isinstance(part, LoadCapabilityReturnPart):
                seen_read = True
            elif isinstance(part, UserPromptPart) and seen_read:
                followup = True
    intents = dict(_INTENTS)
    if bindings:
        intents[SELECTED_CARD] = Intent(
            "Read the object selected on this card. Choose one of its published readings.",
            {name: Branch(name) for name in bindings},
        )

    result = {}
    for name, spec in intents.items():
        selected = name == SELECTED_CARD
        branches = {
            view: PreparedBranch.prepare(
                branch,
                tools[branch.operation],
                bindings[branch.operation] if selected else {},
            )
            for view, branch in spec.branches.items()
        }
        validator = _IntentValidator(name, spec, branches, ctx.deps, selected, followup)
        required = set.intersection(*(branch.required for branch in branches.values()))
        if name == "read_events":
            required.discard("scope")
        elif not selected:
            required -= _PAGE_DEFAULT_FIELDS - (
                {"scope", "range", "ticker", "listing"} if followup else set()
            )
        props = {
            key: _alternatives(
                [branch.properties[key] for branch in branches.values() if key in branch.properties]
                + ([] if key in required else [{"type": "null"}])
            )
            for key in dict.fromkeys(
                key for branch in branches.values() for key in branch.properties
            )
        }
        if spec.selector:
            props = {spec.selector: _enum(validator.choices), **props}
            if (name != "read_security_research" or followup) and (
                not selected or len(branches) > 1
            ):
                required.add(spec.selector)
            else:
                props[spec.selector] = _alternatives([props[spec.selector], {"type": "null"}])
        if spec.flag:
            props[spec.flag] = _alternatives([{"type": "boolean"}, {"type": "null"}])
        definition = ToolDefinition(
            name=name,
            description=spec.description,
            strict=ctx.model.system != "anthropic" or name in _ANTHROPIC_STRICT_INTENTS,
            parameters_json_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": props,
                "required": [key for key in props if key in required],
            },
        )
        result[name] = IntentTool(
            toolset=registry,
            tool_def=definition,
            max_retries=ctx.max_retries,
            args_validator=_BoundedValidator(validator),
            branches=branches,
        )
    return result
