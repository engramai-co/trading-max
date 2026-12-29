"""Project immutable snapshot artifacts into dashboard-compatible data."""

from __future__ import annotations

from contextlib import suppress

from trading_max.reference import CatalogSecurityMaster, SecurityMasterCatalog
from trading_max.research.held_funds import SECURITY_MASTER_KEY, fund_listing
from trading_max.research.listing import broker_listing

from .artifacts import ArtifactStore
from .models import SnapshotManifest
from .projections.broker import broker_balances, overlay_live_broker_snapshot, positions_observed_at
from .projections.day_change import holding_day_changes
from .projections.listings import HoldingListingCalendars
from .projections.nav import intraday_nav_points, latest_daily_return, latest_twr, nav_series
from .projections.research import option_rows, technical_rows, valuation_rows
from .projections.values import JsonObject, nullable_number, number_value


def risk_metrics(raw: JsonObject) -> JsonObject:
    benchmark = str(raw.get("benchmark_ticker") or "VOO")
    return {
        "sharpe": nullable_number(raw.get("sharpe", raw.get("sharpe_sonia"))),
        "sortino": nullable_number(raw.get("sortino", raw.get("sortino_sonia"))),
        "calmar": nullable_number(raw.get("calmar_ratio")),
        "informationRatio": nullable_number(raw.get("information_ratio")),
        "volatility": nullable_number(raw.get("annualized_volatility")),
        "maxDrawdown": nullable_number(raw.get("max_drawdown")),
        "currentDrawdown": nullable_number(raw.get("current_drawdown")),
        "benchmarkReturn": nullable_number(raw.get("benchmark_total_return")),
        "twr": nullable_number(raw.get("twr_total_return")),
        "annualizedReturn": nullable_number(raw.get("annualized_return")),
        "benchmark": "VOO" if benchmark == "VUAG" else benchmark,
    }


Identity = tuple[str, str]


def _identity(ticker: object, isin: object) -> Identity:
    return str(ticker or "").strip().upper(), str(isin or "").strip().upper()


def _same_security(left: Identity, right: Identity) -> bool:
    """ISINs decide when both sides carry one, so a shared ticker never joins two securities."""

    if left[1] and right[1]:
        return left[1] == right[1]
    return bool(left[0]) and left[0] == right[0]


def _fund_identities(lookthrough: JsonObject) -> list[Identity]:
    """The broker positions the look-through treated as funds.

    Current snapshots list them by the broker's own identifiers, however their
    issuer holdings reconciled. An older snapshot has only its source rows,
    which carry the same identifiers, so until the look-through runs again a
    fund whose issuer weights did not reconcile is not named.
    """

    recorded = lookthrough.get("fundPositions")
    rows = recorded if isinstance(recorded, list) else lookthrough.get("sources") or []
    return [_identity(row.get("ticker"), row.get("isin")) for row in rows if isinstance(row, dict)]


def benchmark_series(raw: JsonObject) -> dict[str, list[JsonObject]]:
    result: dict[str, list[JsonObject]] = {}
    payload = raw.get("benchmark_series")
    if not isinstance(payload, dict):
        return result
    for ticker, raw_points in payload.items():
        if not isinstance(raw_points, list):
            continue
        points: list[JsonObject] = []
        for point in raw_points:
            if not isinstance(point, dict):
                continue
            date = str(point.get("date") or "")
            close = nullable_number(point.get("close"))
            if date and close is not None:
                points.append({"date": date, "close": close})
        if points:
            result[str(ticker).upper()] = points
    return result


def _empty_lookthrough(
    *,
    invested_value: float,
    cash_value: float,
) -> JsonObject:
    """Keep older immutable snapshots readable before their next full refresh."""
    return {
        "available": False,
        "generatedAt": None,
        "brokerAsOf": None,
        "investedValueGbp": invested_value,
        "cashValueGbp": cash_value,
        "directValueGbp": 0.0,
        "etfValueGbp": 0.0,
        "lookthroughValueGbp": 0.0,
        "nonSecurityValueGbp": invested_value,
        "lookthroughCoveragePct": 0.0,
        "underlyingCount": 0,
        "countryBasis": "country of risk / official fund geography",
        "countryAllocation": [],
        "industryBasis": "official fund sector allocation / direct equity sector",
        "industryAllocation": [],
        "gicsSubIndustryBasis": ("GICS sub-industry assigned by the versioned security master"),
        "gicsCoveragePct": 0.0,
        "gicsPortfolioCoveragePct": 0.0,
        "gicsEligibleValueGbp": 0.0,
        "gicsClassifiedValueGbp": 0.0,
        "gicsPendingValueGbp": 0.0,
        "gicsNotApplicableValueGbp": invested_value,
        "gicsSubIndustryAllocation": [],
        "positions": [],
        "sources": [],
    }


def _normalize_account_analysis_payload(payload: JsonObject) -> JsonObject:
    """Project legacy immutable account-analysis values onto the current contract."""

    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        return payload

    normalized_accounts: JsonObject = {}
    changed = False
    for code, raw_account in accounts.items():
        if not isinstance(raw_account, dict):
            normalized_accounts[code] = raw_account
            continue
        account = dict(raw_account)
        if account.get("accountType") == "historical-cfd":
            account["accountType"] = "cfd-imported"
        elif account.get("account_type") == "historical-cfd":
            account["account_type"] = "cfd-imported"
        if str(code).upper() == "C" and account.get("name") != "CFD":
            account["name"] = "CFD"
        changed = changed or account != raw_account
        normalized_accounts[code] = account

    if not changed:
        return payload
    return {**payload, "accounts": normalized_accounts}


def published_lookthrough(store: ArtifactStore, run_id: str) -> JsonObject:
    lookthrough = store.read_json(run_id, "account/lookthrough_metrics.json")
    lookthrough.setdefault(
        "industryBasis", "official fund sector allocation / direct equity sector"
    )
    lookthrough.setdefault("industryAllocation", [])
    lookthrough.setdefault(
        "gicsSubIndustryBasis",
        "GICS sub-industry assigned by the versioned security master",
    )
    lookthrough.setdefault("gicsCoveragePct", 0.0)
    lookthrough.setdefault(
        "gicsPortfolioCoveragePct",
        lookthrough.get("gicsCoveragePct", 0.0),
    )
    lookthrough.setdefault("gicsEligibleValueGbp", 0.0)
    lookthrough.setdefault("gicsClassifiedValueGbp", 0.0)
    lookthrough.setdefault("gicsPendingValueGbp", 0.0)
    lookthrough.setdefault("gicsNotApplicableValueGbp", 0.0)
    lookthrough.setdefault("gicsSubIndustryAllocation", [])
    return lookthrough


def positions_aligned(broker: JsonObject, status: JsonObject) -> bool:
    return (
        not broker.get("aligned_totals")
        and not any(row.get("status") in {"retained", "unavailable"} for row in status.values())
        and all(
            (stamp := positions_observed_at(row))
            and stamp == (row.get("fetched_at") or row.get("fetched_at_utc"))
            and row.get("positions_status") in (None, "verified")
            for code, row in broker["accounts"].items()
            if code in ("A", "B")
        )
    )


def published_positions(
    store: ArtifactStore,
    run_id: str,
    broker: JsonObject,
    account_codes,
    total_value: float | None,
    lookthrough: JsonObject,
    status: JsonObject,
) -> list[JsonObject]:
    aligned = positions_aligned(broker, status)
    fund_identities = _fund_identities(lookthrough)
    catalog = CatalogSecurityMaster.default()
    with suppress(FileNotFoundError):
        catalog = CatalogSecurityMaster(
            SecurityMasterCatalog.model_validate(store.read_json(run_id, SECURITY_MASTER_KEY))
        )
    try:
        diluted_cost_raw = store.read_json(run_id, "account/diluted_cost_metrics.json")
    except FileNotFoundError:
        diluted_cost_by_key: dict[tuple[str, str], JsonObject] = {}
    else:
        diluted_cost_by_key = {
            (str(row.get("account")), str(row.get("ticker"))): row
            for row in diluted_cost_raw.get("holdings", [])
            if isinstance(row, dict)
        }
    try:
        day_attribution = store.read_json(run_id, "account/attribution/day.json")
    except (FileNotFoundError, TypeError, ValueError):
        day_attribution = None
    listing_calendars = HoldingListingCalendars(
        lambda key: store.read_json(run_id, key), {isin for _, isin in fund_identities}
    )
    day_changes = holding_day_changes(
        day_attribution,
        {code: broker["accounts"][code] for code in account_codes},
        listing_calendar=listing_calendars.name,
    )
    holdings: list[JsonObject] = []
    for account in account_codes:
        account_day_changes = day_changes.get(account, [])
        for index, position in enumerate(broker["accounts"][account].get("positions", [])):
            ticker = str(position.get("ticker"))
            listing = broker_listing(str(position.get("broker_ticker") or ""))
            listing_market = listing.partition(":")[0] if listing else None
            if listing_market is None and ticker.upper().endswith(".L"):
                listing_market = "LSE"
            current = number_value(position.get("current_value_gbp"))
            cost = number_value(position.get("total_cost_gbp"))
            quantity = number_value(position.get("quantity"))
            current_price = number_value(position.get("current_price"))
            price_currency = str(position.get("price_currency") or "GBP")
            diluted_cost = diluted_cost_by_key.get(
                (account, ticker),
                {},
            )
            diluted_cost_per_share_gbp = nullable_number(
                diluted_cost.get("diluted_cost_per_share_gbp")
            )
            snapshot_fx_rate_native_per_gbp: float | None = None
            if price_currency == "GBP":
                snapshot_fx_rate_native_per_gbp = 1.0
            elif quantity and current and current_price:
                current_price_gbp = current / quantity
                if current_price_gbp:
                    snapshot_fx_rate_native_per_gbp = current_price / current_price_gbp
            diluted_cost_per_share_native = (
                diluted_cost_per_share_gbp * snapshot_fx_rate_native_per_gbp
                if diluted_cost_per_share_gbp is not None
                and snapshot_fx_rate_native_per_gbp is not None
                else None
            )
            day_change = account_day_changes[index] if index < len(account_day_changes) else None
            identity = _identity(position.get("ticker"), position.get("isin"))
            fund = next(
                (known for known in fund_identities if _same_security(identity, known)), None
            )
            holdings.append(
                {
                    "account": account,
                    "ticker": ticker,
                    "name": str(position.get("name")),
                    "listingMarket": listing_market,
                    "quantity": quantity,
                    "currentPrice": current_price,
                    "priceCurrency": price_currency,
                    "dilutedCostGbp": nullable_number(diluted_cost.get("diluted_cost_gbp")),
                    "dilutedCostPerShareGbp": diluted_cost_per_share_gbp,
                    "dilutedCostPerShareNative": diluted_cost_per_share_native,
                    "dilutedCostCurrency": price_currency,
                    "snapshotFxRateNativePerGbp": snapshot_fx_rate_native_per_gbp,
                    "fxImpactGbp": nullable_number(position.get("fx_impact_gbp")),
                    "currentValueGbp": current,
                    "costGbp": cost,
                    "pnlGbp": number_value(position.get("unrealized_profit_loss_gbp")),
                    "pnlPct": current / cost - 1.0 if cost else 0.0,
                    "allocationPct": current / total_value if aligned and total_value else None,
                    "dayChangeGbp": day_change.gbp if day_change else None,
                    "dayChangePct": day_change.share if day_change else None,
                    "dayChangeDate": day_change.date if day_change else None,
                    "dayChangeClosedOn": day_change.closed_on if day_change else None,
                    "isFund": fund is not None,
                    "researchTicker": listing.ticker
                    if (listing := fund_listing(position, catalog))
                    else None,
                    "fundIsin": (identity[1] or fund[1] or None) if fund is not None else None,
                }
            )
    holdings.sort(key=lambda item: item["currentValueGbp"], reverse=True)
    return holdings


def broker_totals(broker: JsonObject) -> JsonObject:
    return {
        "unrealized_profit_loss_gbp": sum(
            number_value(row.get("unrealized_profit_loss_gbp"))
            for code, row in broker["accounts"].items()
            if code in ("A", "B")
        ),
        **broker_balances(broker),
    }


def published_broker(store: ArtifactStore, run_id: str) -> JsonObject:
    broker = store.read_json(run_id, "account/broker_snapshot_metrics.json")
    try:
        live_broker = store.read_json(run_id, "account/intraday/broker_values.json")
    except (FileNotFoundError, TypeError, ValueError):
        live_broker = None
    return overlay_live_broker_snapshot(broker, live_broker)


def published_account_status(store: ArtifactStore, manifest: SnapshotManifest) -> JsonObject:
    key = "account/nav/status.json"
    if any(ref.key == key for ref in manifest.artifacts):
        return store.read_json(manifest.run_id, key)
    return {}


def build_dashboard_data(
    store: ArtifactStore,
    manifest: SnapshotManifest | None = None,
    *,
    include_history: bool = True,
) -> JsonObject:
    manifest = manifest or store.latest_manifest()
    if manifest is None:
        raise FileNotFoundError("no snapshot has been published")
    run_id = manifest.run_id
    broker = published_broker(store, run_id)
    status = published_account_status(store, manifest)
    account_codes = tuple(code for code in ("A", "B") if code in broker["accounts"])
    synthetic = store.read_json(run_id, "account/synthetic_nav_metrics.json")
    policy_raw = store.read_json(run_id, "account/policy_metrics.json")
    try:
        technical_raw = store.read_json(run_id, "research/technical.json")
    except FileNotFoundError:
        technical_raw = {"as_of": "", "rows": []}
    try:
        valuation_raw = store.read_json(run_id, "research/valuation.json")
    except FileNotFoundError:
        valuation_raw = {"as_of": "", "rows": []}
    try:
        options_raw = store.read_json(run_id, "research/options.json")
    except FileNotFoundError:
        options_raw = technical_raw
    account_nav = {
        code: store.read_text(run_id, f"account/nav/daily_nav_{code.lower()}.csv")
        for code in account_codes
    }
    nav_a, nav_b = account_nav.get("A", ""), account_nav.get("B", "")
    try:
        nav_c = store.read_text(run_id, "account/nav/daily_nav_c.csv")
    except FileNotFoundError:
        nav_c = None
    try:
        cfd_metrics_raw = store.read_json(run_id, "account/cfd_metrics.json")
    except FileNotFoundError:
        cfd_metrics_raw = None
    try:
        cfd_analysis_raw = store.read_json(run_id, "account/cfd_analysis.json")
    except FileNotFoundError:
        cfd_analysis_raw = None
    intraday_nav = None
    cash_flows: dict[str, JsonObject] = {}
    if include_history:
        try:
            intraday_nav = store.read_json(
                run_id,
                "account/nav/valuation_history.json",
            )
        except (FileNotFoundError, TypeError, ValueError):
            try:
                intraday_nav = store.read_json(run_id, "account/nav/intraday_anchors.json")
            except (FileNotFoundError, TypeError, ValueError):
                intraday_nav = None
        for profile, code in (("invest", "a"), ("isa", "b")):
            with suppress(FileNotFoundError, TypeError, ValueError):
                cash_flows[profile] = store.read_json(run_id, f"account/nav/cash_flows_{code}.json")
    try:
        account_analysis_raw = store.read_json(run_id, "account/analysis_metrics.json")
    except FileNotFoundError:
        account_analysis_raw = {}
    else:
        account_analysis_raw = _normalize_account_analysis_payload(account_analysis_raw)
    try:
        account_reviews_raw = store.read_json(run_id, "account/account_reviews.json")
    except FileNotFoundError:
        account_reviews_raw = {}
    try:
        realized_report = store.read_json(run_id, "account/realized_metrics.json")
    except FileNotFoundError:
        realized_report = {}
    try:
        capital_recovery = store.read_json(run_id, "account/capital_recovery.json")
    except FileNotFoundError:
        capital_recovery = None

    totals = broker_totals(broker)
    total_value = totals["total_value_gbp"]
    total_cash = totals["cash_gbp"]
    total_invested = totals["investments_value_gbp"]
    try:
        lookthrough = published_lookthrough(store, run_id)
    except FileNotFoundError:
        lookthrough = (
            _empty_lookthrough(invested_value=total_invested, cash_value=total_cash)
            if total_invested is not None and total_cash is not None
            else None
        )
    holdings = published_positions(
        store, run_id, broker, account_codes, total_value, lookthrough or {}, status
    )

    account_names = {"A": "Invest", "B": "Stocks ISA"}
    daily_returns = {
        "A": latest_daily_return(nav_a),
        "B": latest_daily_return(nav_b),
    }
    cumulative_returns = {
        "A": latest_twr(nav_a),
        "B": latest_twr(nav_b),
    }
    accounts: list[JsonObject] = []
    for code in account_codes:
        raw = broker["accounts"][code]
        risk = synthetic[code]
        total = number_value(raw.get("total_value_gbp"))
        state = status.get(code, {}).get("status")
        flows = (
            None
            if status.get(code, {}).get("baselineOnly")
            else nullable_number(risk.get("net_external_flows_gbp"))
        )
        accounts.append(
            {
                "code": code,
                "name": account_names[code],
                "profile": str(raw.get("profile") or ""),
                "asOf": str(raw.get("fetched_at") or raw.get("fetched_at_utc") or ""),
                "totalValueGbp": total,
                "cashGbp": number_value(raw.get("cash_gbp")),
                "investedGbp": number_value(raw.get("investments_value_gbp")),
                "totalCostGbp": number_value(raw.get("total_cost_gbp")),
                "realizedPnlGbp": number_value(raw.get("realized_profit_loss_gbp")),
                "unrealizedPnlGbp": number_value(raw.get("unrealized_profit_loss_gbp")),
                "netExternalFlowsGbp": flows,
                "capitalDeltaGbp": total - flows if flows is not None else None,
                "twr": cumulative_returns[code],
                "dailyReturn": daily_returns[code],
                "accountType": "investable",
                "isInvestable": True,
                "navQuality": state
                if state in ("retained", "baseline")
                else "synthetic_market_nav",
            }
        )

    cfd_raw = cfd_metrics_raw or synthetic.get("C")
    cfd_summary: JsonObject | None = None
    if isinstance(cfd_raw, dict):
        cfd_value = nullable_number(cfd_raw.get("ending_nav_gbp"))
        cfd_realized = nullable_number(
            cfd_raw.get("realized_profit_loss_gbp", cfd_raw.get("period_net_gbp")),
        )
        cfd_summary = {
            "code": "C",
            "name": "CFD",
            "profile": "CFD",
            "asOf": str(cfd_raw.get("last_event_date") or cfd_raw.get("end") or ""),
            "endingValueGbp": cfd_value,
            "netExternalFlowsGbp": nullable_number(cfd_raw.get("net_external_flows_gbp")),
            "realizedPnlGbp": cfd_realized,
            "reconciliationGapGbp": nullable_number(cfd_raw.get("reconciliation_gap_gbp")),
            "reconciliationStatus": str(cfd_raw.get("reconciliation_status") or "unknown"),
            "closedPositions": int(number_value(cfd_raw.get("closed_positions"))),
            "overnightChargesGbp": nullable_number(cfd_raw.get("overnight_charges_gbp")),
            "closedGrossPnlGbp": nullable_number(cfd_raw.get("closed_gross_pnl_gbp")),
            "fxFeesGbp": nullable_number(cfd_raw.get("fx_fees_gbp")),
            "closedAfterFxPnlGbp": nullable_number(cfd_raw.get("closed_after_fx_pnl_gbp")),
            "dividendAdjustmentsGbp": nullable_number(cfd_raw.get("dividend_adjustments_gbp")),
            "netRealisedPnlGbp": nullable_number(cfd_raw.get("realized_profit_loss_gbp")),
            "financingToGrossRatio": nullable_number(cfd_raw.get("financing_to_gross_ratio")),
            "financingToNetRatio": nullable_number(cfd_raw.get("financing_to_net_ratio")),
            "pnlSharpeProxy": nullable_number(cfd_raw.get("pnl_sharpe_proxy")),
            "maxDrawdownGbp": nullable_number(cfd_raw.get("max_drawdown_gbp")),
            "navQuality": str(cfd_raw.get("nav_quality") or "realized_cash_equity_proxy"),
            "trueNavAvailable": bool(cfd_raw.get("true_nav_available", False)),
            "source": str(cfd_raw.get("source") or ""),
            "warning": str(cfd_raw.get("warning") or ""),
            "staleAfterDays": 14,
            "isStale": False,
            "accountStatus": "active",
            "staleRemindersEnabled": True,
        }
        import_status = cfd_raw.get("import_status")
        if not isinstance(import_status, dict) and isinstance(cfd_analysis_raw, dict):
            import_status = cfd_analysis_raw.get("import_status")
        if isinstance(import_status, dict):
            cfd_summary.update(
                {
                    "importedFiles": int(number_value(import_status.get("imported_files"))),
                    "lastImportedAt": import_status.get("last_imported_at"),
                    "coverageStartDate": import_status.get("coverage_start_date"),
                    "coverageEndDate": import_status.get("coverage_end_date"),
                    "latestEventAt": import_status.get("latest_event_at"),
                    "staleAfterDays": int(
                        number_value(import_status.get("stale_after_days"), 14.0)
                    ),
                    "isStale": bool(import_status.get("is_stale", False)),
                    "accountStatus": str(import_status.get("account_status") or "active"),
                    "staleRemindersEnabled": bool(
                        import_status.get("stale_reminders_enabled", True)
                    ),
                }
            )
        accounts.append(
            {
                "code": "C",
                "name": "CFD",
                "profile": "CFD",
                "asOf": cfd_summary["asOf"],
                "totalValueGbp": cfd_value,
                "cashGbp": cfd_value,
                "investedGbp": 0.0,
                "totalCostGbp": 0.0,
                "realizedPnlGbp": cfd_realized,
                "unrealizedPnlGbp": 0.0,
                "netExternalFlowsGbp": cfd_summary["netExternalFlowsGbp"],
                "capitalDeltaGbp": (
                    cfd_value - cfd_summary["netExternalFlowsGbp"]
                    if cfd_value is not None and cfd_summary["netExternalFlowsGbp"] is not None
                    else None
                ),
                "twr": None,
                "dailyReturn": None,
                "accountType": "cfd-imported",
                "isInvestable": False,
                "navQuality": cfd_summary["navQuality"],
            }
        )

    series = nav_series(nav_a, nav_b, nav_c, statuses=status)
    latest_model_return = (
        sum(
            (account["dailyReturn"] or 0.0) * account["totalValueGbp"]
            for account in accounts
            if account["isInvestable"]
        )
        / total_value
        if total_value
        else 0.0
    )
    technical = technical_rows(technical_raw)
    valuations = valuation_rows(valuation_raw)
    research_as_of = max(
        str(technical_raw.get("as_of") or ""),
        str(valuation_raw.get("as_of") or ""),
    )
    updated = manifest.created_at.isoformat()
    account_analysis_accounts = dict(account_analysis_raw.get("accounts") or {})
    account_analysis_details = dict(account_analysis_raw.get("details") or {})
    if cfd_summary is None:
        account_analysis_accounts.pop("C", None)
        account_analysis_details.pop("C", None)

    return {
        "generatedAt": updated,
        "brokerAsOf": str(broker.get("generated_at_utc") or ""),
        "positionAsOf": {
            code: positions_observed_at(broker["accounts"][code]) for code in account_codes
        },
        "researchAsOf": research_as_of,
        "totalValueGbp": total_value,
        "householdTotalValueGbp": (
            None
            if total_value is None or (cfd_summary and cfd_summary["endingValueGbp"] is None)
            else total_value + (cfd_summary["endingValueGbp"] if cfd_summary else 0.0)
        ),
        "totalCashGbp": total_cash,
        "totalInvestedGbp": total_invested,
        "totalUnrealizedPnlGbp": totals["unrealized_profit_loss_gbp"],
        "latestModelDayReturn": None
        if broker.get("aligned_totals")
        or (series and series[-1]["total"] is None)
        or any(v["status"] != "current" for v in status.values())
        else latest_model_return,
        "accounts": accounts,
        "accountAnalysis": account_analysis_accounts,
        "accountReviews": account_reviews_raw.get("accounts", {}),
        "accountReport": {
            "realized": realized_report,
            "policy": policy_raw,
            "nav": synthetic,
            "analysis": account_analysis_details,
            "capitalRecovery": capital_recovery,
        },
        "cfd": cfd_summary,
        "cfdReview": cfd_analysis_raw,
        "holdings": holdings,
        "nav": series,
        "intradayNav": intraday_nav_points(intraday_nav, cash_flows),
        "risk": {code: risk_metrics(synthetic[code]) for code in account_codes},
        "benchmarkSeries": benchmark_series(technical_raw),
        "technical": technical,
        "options": option_rows(options_raw),
        "valuations": valuations,
        "lookthrough": lookthrough,
        "policy": {
            "winRate": nullable_number((policy_raw.get("a_campaign") or {}).get("win_rate")),
            "payoff": nullable_number((policy_raw.get("a_campaign") or {}).get("payoff")),
            "profitFactor": nullable_number(
                (policy_raw.get("a_campaign") or {}).get("profit_factor")
            ),
            "expectancy": nullable_number((policy_raw.get("a_campaign") or {}).get("expectancy")),
            "isaBuckets": [
                {
                    "bucket": str(row.get("Bucket")),
                    "realizedNet": nullable_number(row.get("realized_net")),
                    "turnover": nullable_number(row.get("gross_turnover")),
                    "compliance": number_value(row.get("q90_compliance")),
                }
                for row in policy_raw.get("b_policy", [])
            ],
        },
    }
