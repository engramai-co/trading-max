"""Read-only Trading 212 adapter and normalized broker snapshot contracts.

The adapter intentionally exposes account data and official history exports
only. It has no order placement/cancellation methods. This adapter is the sole
broker/account ingestion boundary for the production worker.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
import re
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from datetime import UTC, date, datetime
from datetime import time as datetime_time
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Self
from urllib.parse import urlparse

import httpx
from pydantic import Field, field_validator

from trading_max.credentials import (
    DEFAULT_CREDENTIAL_SERVICE,
    configured_credential_service,
    legacy_credential_lookup_enabled,
)
from trading_max.domain.broker_balance import (
    parse_broker_decimal,
    reconcile_broker_balance,
    reconcile_broker_components,
)
from trading_max.domain.contracts import DomainModel

API_BASE_URLS = {
    "demo": "https://demo.trading212.com/api/v0",
    "live": "https://live.trading212.com/api/v0",
}
EXPORT_POST_PATH = "/equity/history/exports"
_REQUEST_INTERVALS = {
    ("GET", "/equity/account/summary"): 5.0,
    ("GET", "/equity/positions"): 1.0,
    ("GET", "/equity/orders"): 5.0,
    ("GET", "/equity/history/dividends"): 3.0,
    ("GET", "/equity/history/orders"): 3.0,
    ("GET", "/equity/history/transactions"): 3.0,
    ("GET", EXPORT_POST_PATH): 60.0,
    ("POST", EXPORT_POST_PATH): 30.0,
}
_MAX_REQUEST_ATTEMPTS = 4
_MAX_REQUEST_WAIT = 65.0
FINISHED_EXPORT_STATUSES = frozenset({"Canceled", "Failed", "Finished"})
REQUIRED_EXPORT_COLUMNS = frozenset(
    {
        "Action",
        "Time (UTC)",
        "ISIN",
        "Ticker",
        "Name",
        "ID",
        "No. of shares",
        "Price / share",
        "Exchange rate",
        "Total",
        "Currency conversion fee",
    }
)
CASH_EXPORT_COLUMNS = frozenset({"Action", "Time (UTC)", "ID", "Total", "Currency (Total)"})
CASH_ONLY_ACTIONS = frozenset(
    {
        "deposit",
        "withdrawal",
        "interest on cash",
        "lending interest",
        "card debit",
        "spending cashback",
        "currency conversion",
    }
)
KEYCHAIN_SERVICE = "com.engram.trading-max.trading212"
LEGACY_KEYCHAIN_SERVICE = "portfolio-research-trading212-api"
SETTINGS_KEYCHAIN_SERVICE = DEFAULT_CREDENTIAL_SERVICE
KEYCHAIN_EXECUTABLE = "/usr/bin/security"


class Trading212Error(RuntimeError):
    """Base error for failed or unsafe broker operations."""

    code = "provider_unavailable"
    retryable = True


class Trading212CredentialsError(Trading212Error):
    """Raised when a profile's credentials are unavailable or malformed."""

    code = "provider_auth_failed"
    retryable = False


class Trading212HTTPError(Trading212Error):
    """Keep the broker status without exposing its response body to settings."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = status_code in {408, 429} or status_code >= 500
        self.code = (
            "provider_auth_failed"
            if status_code == 401
            else "provider_permission_denied"
            if status_code == 403
            else "provider_rate_limited"
            if status_code == 429
            else "provider_unavailable"
            if self.retryable
            else "provider_request_rejected"
        )


class Trading212RateLimitError(Trading212HTTPError):
    """Retryable throttling after the request's attempt or wait budget is exhausted."""

    def __init__(self, path: str, wait: float) -> None:
        self.retry_after_seconds = max(1, math.ceil(wait))
        super().__init__(
            429,
            f"Trading 212 rate limit reached for {path} (HTTP 429). "
            f"Retry in at least {self.retry_after_seconds} seconds.",
        )


class Trading212ExportError(Trading212Error):
    """Raised when an asynchronous broker export is invalid or fails."""


class Trading212ExportSchemaError(Trading212ExportError):
    """A deterministic export contract failure that retrying cannot repair."""

    code = "provider_invalid_output"
    retryable = False


class Trading212ReconciliationError(Trading212Error):
    """Broker balance or ledger reconciliation mismatch with allow-listed failed items."""

    code = "broker_reconciliation_failed"

    def __init__(self, message: str, *, failed_checks: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.failed_checks = failed_checks


def _profile_token(profile: str) -> str:
    clean = profile.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", clean):
        raise ValueError("profile must contain only letters, numbers, '-' or '_'")
    return clean


def _environment_prefix(profile: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", _profile_token(profile).upper())


def _keychain_locations(profile: str) -> tuple[tuple[str, str], ...]:
    """Return this installation's credential locations in authoritative order."""

    locations = [
        (configured_credential_service(), f"trading212:{profile}"),
    ]
    if legacy_credential_lookup_enabled():
        locations.extend(
            [
                (KEYCHAIN_SERVICE, profile),
                (LEGACY_KEYCHAIN_SERVICE, profile),
            ]
        )
    return tuple(dict.fromkeys(locations))


def _keychain_credentials(profile: str) -> tuple[str, str] | None:
    """Read one JSON credential pair without ever printing the secret."""

    keyring_locations = _keychain_locations(profile)
    try:
        import keyring

        for service, account in keyring_locations:
            payload_text = keyring.get_password(service, account)
            if not payload_text:
                continue
            payload = json.loads(payload_text)
            api_key = str(payload.get("api_key", "")).strip()
            api_secret = str(payload.get("api_secret", "")).strip()
            if api_key and api_secret:
                return api_key, api_secret
    except Exception:  # noqa: S110
        pass

    for service, account in keyring_locations:
        try:
            result = subprocess.run(  # noqa: S603
                [
                    KEYCHAIN_EXECUTABLE,
                    "find-generic-password",
                    "-a",
                    account,
                    "-s",
                    service,
                    "-w",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            return None
        if result.returncode != 0:
            continue
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise Trading212CredentialsError(
                f"invalid Trading 212 credential JSON in Keychain profile {profile!r}"
            ) from exc
        api_key = str(payload.get("api_key", "")).strip()
        api_secret = str(payload.get("api_secret", "")).strip()
        if not api_key or not api_secret:
            raise Trading212CredentialsError(
                f"incomplete Trading 212 credentials in Keychain profile {profile!r}"
            )
        return api_key, api_secret
    return None


class Trading212Credentials(DomainModel):
    profile: str = Field(min_length=1)
    api_key: str = Field(min_length=1)
    api_secret: str = Field(min_length=1)

    def fingerprint(self) -> str:
        canonical = json.dumps(
            {"api_key": self.api_key, "api_secret": self.api_secret},
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]

    @classmethod
    def from_sources(cls, profile: str) -> Self:
        normalized = _profile_token(profile)
        token = _environment_prefix(normalized)
        key = ""
        secret = ""
        keychain = _keychain_credentials(normalized)
        if keychain is not None:
            key, secret = keychain
        elif legacy_credential_lookup_enabled():
            key = os.environ.get(f"T212_{token}_API_KEY", "").strip()
            secret = os.environ.get(f"T212_{token}_API_SECRET", "").strip()
        if not key or not secret:
            service = configured_credential_service()
            raise Trading212CredentialsError(
                f"missing credentials for profile {normalized!r}; configure Keychain "
                f"service {service!r}, account {f'trading212:{normalized}'!r}"
            )
        return cls(profile=normalized, api_key=key, api_secret=secret)

    @classmethod
    def from_environment(cls, profile: str) -> Self:
        """Backward-compatible name; the scoped credential store is checked first."""

        return cls.from_sources(profile)


def default_data_root() -> Path:
    """Return private broker state outside the Git checkout."""

    override = os.environ.get("T212_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".local" / "share" / "trading-max" / "trading212"


def utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def export_window(
    start: date,
    end: date,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Convert inclusive dates into an API-safe UTC interval."""

    now_utc = (now or datetime.now(UTC)).astimezone(UTC)
    if end < start:
        raise ValueError("export end date cannot be before start date")
    if end > now_utc.date():
        raise ValueError("export end date cannot be in the future")
    start_at = datetime.combine(start, datetime_time.min, tzinfo=UTC)
    end_at = (
        now_utc
        if end == now_utc.date()
        else datetime.combine(end, datetime_time.max, tzinfo=UTC).replace(microsecond=0)
    )
    if end_at <= start_at:
        raise ValueError("export interval must contain at least one second")
    return start_at, end_at


class BrokerAccountSummary(DomainModel):
    account_id: str | None = None
    currency: str = "GBP"
    total_value: Decimal
    cash_available: Decimal
    investments_value: Decimal
    investments_cost: Decimal
    realized_profit_loss: Decimal
    unrealized_profit_loss: Decimal
    cash_reserved_for_orders: Decimal = Decimal("0")
    cash_in_pies: Decimal = Decimal("0")

    @field_validator(
        "total_value",
        "cash_available",
        "investments_value",
        "investments_cost",
        "realized_profit_loss",
        "unrealized_profit_loss",
        "cash_reserved_for_orders",
        "cash_in_pies",
        mode="before",
    )
    @classmethod
    def decimalize(cls, value: object) -> Decimal:
        return _decimal(value)

    @property
    def cash_total(self) -> Decimal:
        """Account cash as the broker's total counts it.

        Available and reserved cash always count. Pie cash is added only when
        it brings cash plus investments closer to the total, so it is never
        counted twice.
        """

        cash = self.cash_available + self.cash_reserved_for_orders
        if not self.cash_in_pies:
            return cash
        gap = abs(cash + self.investments_value - self.total_value)
        gap_with_pies = abs(cash + self.cash_in_pies + self.investments_value - self.total_value)
        return cash + self.cash_in_pies if gap_with_pies < gap else cash


class BrokerPosition(DomainModel):
    ticker: str
    broker_ticker: str = ""
    name: str = ""
    isin: str = ""
    quantity: Decimal
    current_price: Decimal
    price_currency: str = "GBP"
    current_value_gbp: Decimal
    total_cost_gbp: Decimal
    unrealized_profit_loss_gbp: Decimal
    fx_impact_gbp: Decimal | None = None
    average_price_paid: Decimal | None = None

    @field_validator(
        "quantity",
        "current_price",
        "current_value_gbp",
        "total_cost_gbp",
        "unrealized_profit_loss_gbp",
        "fx_impact_gbp",
        mode="before",
    )
    @classmethod
    def decimalize(cls, value: object) -> Decimal | None:
        return None if value is None else _decimal(value)


class BrokerSnapshot(DomainModel):
    schema_version: int = 1
    profile: str
    environment: str
    fetched_at: datetime
    account: BrokerAccountSummary
    positions: list[BrokerPosition]
    reconciliation: ReconciliationResult | None = None


class BrokerSnapshotReconciliation(DomainModel):
    """Audit the independently fetched account summary and position list."""

    position_value_gbp: Decimal
    investments_value_gbp: Decimal
    pie_cash_in_investments_gbp: Decimal
    position_delta_gbp: Decimal
    position_tolerance_gbp: Decimal
    account_total_delta_gbp: Decimal
    account_total_tolerance_gbp: Decimal
    positions_match_investments: bool
    cash_plus_investments_matches_total: bool


class ReconciliationDifference(DomainModel):
    instrument: str
    identity: str
    ledger_quantity: Decimal
    api_quantity: Decimal
    delta: Decimal


class ReconciliationResult(DomainModel):
    status: Literal["verified", "mismatch", "unverified", "unavailable"]
    coverage: Literal[
        "complete",
        "incomplete",
        "unsupported_corporate_action",
    ] = "complete"
    checked_at: datetime
    tolerance: Decimal
    ledger_instruments: int
    api_instruments: int
    differences: list[ReconciliationDifference] = Field(default_factory=list)
    note: str = ""


def _decimal(value: object) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal("0")
    try:
        return parse_broker_decimal(value, field="broker value")
    except ValueError as exc:
        raise Trading212Error(f"invalid numeric broker value: {value!r}") from exc


def _utc(value: object) -> datetime:
    if isinstance(value, datetime):
        result = value
    else:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        result = result.replace(tzinfo=UTC)
    return result.astimezone(UTC)


def _nonnegative_header_number(value: str | None) -> float | None:
    try:
        number = float(value) if value is not None else math.nan
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


class Trading212RateLimiter:
    """In-memory request pacing and cooldown for one broker account."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._next_request: dict[tuple[str, str], float] = {}
        self._stricter_interval: dict[tuple[str, str], float] = {}
        self._cooldown_until = 0.0

    def reserve(self, endpoint: tuple[str, str], now: float, not_before: float) -> float:
        """Reserve the slot if due; otherwise return how long to wait."""
        with self._lock:
            ready = max(self._next_request.get(endpoint, 0.0), self._cooldown_until, not_before)
            if now < ready:
                return ready - now
            self._next_request[endpoint] = now + self.interval(endpoint)
            return 0.0

    def interval(self, endpoint: tuple[str, str]) -> float:
        return max(_REQUEST_INTERVALS[endpoint], self._stricter_interval.get(endpoint, 0.0))

    def observe(
        self,
        endpoint: tuple[str, str],
        *,
        sent_at: float,
        now: float,
        headers: httpx.Headers,
        reset_delay: float | None,
        cooldown: float | None,
    ) -> None:
        with self._lock:
            limit = _nonnegative_header_number(headers.get("x-ratelimit-limit"))
            period = _nonnegative_header_number(headers.get("x-ratelimit-period"))
            if limit and period is not None:
                self._stricter_interval[endpoint] = period / limit
                self._next_request[endpoint] = max(
                    self._next_request.get(endpoint, 0.0), sent_at + self.interval(endpoint)
                )
            if reset_delay is not None and headers.get("x-ratelimit-remaining") == "0":
                self._next_request[endpoint] = max(
                    self._next_request.get(endpoint, 0.0), now + reset_delay
                )
            if cooldown is not None:
                self._cooldown_until = max(self._cooldown_until, now + cooldown)

    def retry_wait(self, endpoint: tuple[str, str], now: float) -> float:
        with self._lock:
            return max(self._cooldown_until, self._next_request.get(endpoint, 0.0)) - now


class Trading212Client:
    """Allowlisted Trading 212 client.

    Account reads and official history export creation are supported because
    they are needed for the ingestion pipeline. Order placement, cancellation,
    and every other write endpoint are deliberately impossible through this
    class.
    """

    def __init__(
        self,
        credentials: Trading212Credentials,
        *,
        environment: str = "live",
        timeout_seconds: float = 30.0,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        jitter: Callable[[], float] = random.random,
        rate_limiter: Trading212RateLimiter | None = None,
    ) -> None:
        if environment not in API_BASE_URLS:
            raise ValueError(f"environment must be one of {sorted(API_BASE_URLS)}")
        self.credentials = credentials
        self.environment = environment
        self.base_url = API_BASE_URLS[environment]
        self._http = http_client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers={"User-Agent": "trading-max/0.3"},
        )
        self._owns_http_client = http_client is None
        self._auth = httpx.BasicAuth(credentials.api_key, credentials.api_secret)
        self._sleep = sleep
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._jitter = jitter
        self._rate_limiter = rate_limiter or Trading212RateLimiter()
        self._origin = self.base_url.removesuffix("/api/v0")
        self.last_cash_transaction_currencies: dict[str, list[str]] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http_client:
            self._http.close()

    @staticmethod
    def _canonical_path(path: str) -> str:
        parsed = urlparse(path)
        canonical = parsed.path
        if canonical.startswith("/api/v0"):
            canonical = canonical.removeprefix("/api/v0")
        return canonical

    def _api_url(self, path: str) -> str:
        parsed = urlparse(path)
        if parsed.scheme or parsed.netloc:
            raise Trading212Error("absolute API URLs are not accepted")
        if path.startswith("/api/v0/"):
            return f"{self._origin}{path}"
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    @classmethod
    def _assert_allowed(cls, method: str, path: str) -> None:
        canonical = cls._canonical_path(path)
        method = method.upper()
        if (method, canonical) not in _REQUEST_INTERVALS:
            raise Trading212Error(
                f"blocked non-read-only Trading 212 request: {method} {canonical}"
            )

    def _reset_delay(self, headers: httpx.Headers) -> float | None:
        reset = _nonnegative_header_number(headers.get("x-ratelimit-reset"))
        if reset is None:
            return None
        if reset >= 1_000_000_000_000:
            reset /= 1000
        return max(0.0, reset - self._wall_clock())

    def _retry_after(self, headers: httpx.Headers) -> float | None:
        value = headers.get("retry-after")
        if not value:
            return None
        delay = _nonnegative_header_number(value)
        if delay is not None:
            return delay
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            return max(0.0, stamp.timestamp() - self._wall_clock())
        except (ValueError, OverflowError):
            return None

    def _backoff(self, attempt: int, *, floor: float) -> float:
        return min(floor * (2**attempt), 60.0) * (1.0 + 0.2 * self._jitter())

    @staticmethod
    def _error_message(response: httpx.Response) -> str:
        return f"Trading 212 returned HTTP {response.status_code}"

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        method = method.upper()
        self._assert_allowed(method, path)
        canonical = self._canonical_path(path)
        endpoint = (method, canonical)
        url = self._api_url(path)
        retryable_statuses = {429} if method == "POST" else {408, 429, 500, 502, 503, 504}
        remaining_wait = _MAX_REQUEST_WAIT
        not_before = 0.0
        failure: Trading212Error | None = None
        for attempt in range(_MAX_REQUEST_ATTEMPTS):
            while True:
                sent_at = self._monotonic()
                wait = self._rate_limiter.reserve(endpoint, sent_at, not_before)
                if wait <= 0:
                    break
                if wait > remaining_wait:
                    if failure is not None:
                        raise failure
                    raise Trading212RateLimitError(canonical, wait)
                self._sleep(wait)
                remaining_wait -= wait
            try:
                response = self._http.request(
                    method,
                    url,
                    json=json_body,
                    auth=self._auth,
                    follow_redirects=False,
                )
            except httpx.RequestError as exc:
                failure = Trading212Error(
                    f"Trading 212 request failed: {method} {canonical} ({type(exc).__name__})"
                )
                if method == "POST" or attempt + 1 >= _MAX_REQUEST_ATTEMPTS:
                    raise failure from exc
                not_before = self._monotonic() + self._backoff(attempt, floor=1.0)
                continue

            now = self._monotonic()
            reset = self._reset_delay(response.headers)
            cooldown = None
            if response.status_code == 429:
                cooldown = self._retry_after(response.headers)
                if cooldown is None:
                    cooldown = (
                        reset
                        if reset
                        else self._backoff(
                            attempt,
                            floor=max(5.0, min(30.0, self._rate_limiter.interval(endpoint))),
                        )
                    )
                cooldown = max(cooldown, sent_at + self._rate_limiter.interval(endpoint) - now)

            self._rate_limiter.observe(
                endpoint,
                sent_at=sent_at,
                now=now,
                headers=response.headers,
                reset_delay=reset,
                cooldown=cooldown,
            )
            if response.is_error:
                if response.status_code == 429:
                    failure = Trading212RateLimitError(
                        canonical, self._rate_limiter.retry_wait(endpoint, now)
                    )
                else:
                    failure = Trading212HTTPError(
                        response.status_code, self._error_message(response)
                    )
                if response.status_code not in retryable_statuses or (
                    attempt + 1 >= _MAX_REQUEST_ATTEMPTS
                ):
                    raise failure
                if cooldown is None:
                    delay = self._retry_after(response.headers)
                    not_before = now + (
                        self._backoff(attempt, floor=1.0) if delay is None else delay
                    )
                continue
            try:
                return response.json()
            except ValueError as exc:
                raise Trading212Error(
                    f"Trading 212 returned non-JSON data for {method} {canonical}"
                ) from exc
        raise AssertionError("unreachable retry state")

    def account_summary(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/equity/account/summary")
        if not isinstance(payload, dict):
            raise Trading212Error("account summary response was not an object")
        return payload

    def positions(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/equity/positions")
        if not isinstance(payload, list):
            raise Trading212Error("positions response was not a list")
        return payload

    def pending_orders(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/equity/orders")
        if not isinstance(payload, list):
            raise Trading212Error("pending orders response was not a list")
        return payload

    def cash_transactions(
        self,
        *,
        stop_references: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        """Fetch cash movements missing from the richer CSV ledger.

        Trading 212 paginates this endpoint newest-first. Existing references
        let routine syncs stop on the first overlapping page; a first installation walks
        the complete history so transfers to and from the card wallet are not
        lost from NAV reconstruction.
        """

        path = "/equity/history/transactions?limit=50"
        items: list[dict[str, Any]] = []
        observed: dict[str, set[str]] = {}
        self.last_cash_transaction_currencies = {}
        visited_paths: set[str] = set()
        for _ in range(500):
            if path in visited_paths:
                raise Trading212Error("cash transaction pagination repeated a cursor")
            visited_paths.add(path)
            payload = self._request_json("GET", path)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise Trading212Error("cash transactions response was not a paginated object")
            page_items = [item for item in payload["items"] if isinstance(item, dict)]
            for item in page_items:
                reference = str(item.get("reference") or "").strip()
                if reference:
                    observed.setdefault(reference, set()).add(_raw_cash_currency(item))
            overlap = any(
                str(item.get("reference") or "") in stop_references for item in page_items
            )
            items.extend(
                item
                for item in page_items
                if str(item.get("reference") or "") not in stop_references
            )
            next_path = payload.get("nextPagePath")
            if overlap or not next_path:
                self.last_cash_transaction_currencies = {
                    ref: sorted(values) for ref, values in observed.items()
                }
                return items
            text = str(next_path)
            path = (
                text if text.startswith("/") else f"/equity/history/transactions?{text.lstrip('?')}"
            )
        raise Trading212Error("cash transaction pagination exceeded 500 pages")

    def recent_cash_transactions(
        self,
        *,
        stop_references: frozenset[str],
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read only the newest page of cash movements for a live observation.

        Unlike :meth:`cash_transactions`, this never walks older pages. The
        flag is true only when the page reaches a reference already in the
        ledger or the end of the history, so every movement unknown to the
        ledger is present in the returned items.
        """

        payload = self._request_json("GET", "/equity/history/transactions?limit=50")
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise Trading212Error("cash transactions response was not a paginated object")
        page_items = [item for item in payload["items"] if isinstance(item, dict)]
        overlap = any(str(item.get("reference") or "") in stop_references for item in page_items)
        items = [
            item for item in page_items if str(item.get("reference") or "") not in stop_references
        ]
        return items, overlap or not payload.get("nextPagePath")

    def request_export(self, time_from: datetime, time_to: datetime) -> int:
        payload = self._request_json(
            "POST",
            EXPORT_POST_PATH,
            json_body={
                "dataIncluded": {
                    "includeDividends": True,
                    "includeInterest": True,
                    "includeOrders": True,
                    "includeTransactions": True,
                },
                "timeFrom": utc_iso(time_from),
                "timeTo": utc_iso(time_to),
            },
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("reportId"), int):
            raise Trading212ExportError("export request did not return an integer reportId")
        return payload["reportId"]

    def list_exports(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/equity/history/exports")
        if not isinstance(payload, list):
            raise Trading212ExportError("exports response was not a list")
        return payload

    def wait_for_export(
        self,
        report_id: int,
        *,
        poll_seconds: float = 65.0,
        timeout_seconds: float = 15 * 60,
    ) -> dict[str, Any]:
        deadline = self._monotonic() + timeout_seconds
        while True:
            report = next(
                (item for item in self.list_exports() if item.get("reportId") == report_id),
                None,
            )
            if report:
                status = report.get("status")
                if status == "Finished":
                    if not report.get("downloadLink"):
                        raise Trading212ExportError(
                            f"report {report_id} finished without a downloadLink"
                        )
                    return report
                if status in FINISHED_EXPORT_STATUSES:
                    raise Trading212ExportError(f"report {report_id} ended with status {status}")
            if self._monotonic() >= deadline:
                raise TimeoutError(
                    f"report {report_id} did not finish within {timeout_seconds:.0f} seconds"
                )
            self._sleep(poll_seconds)

    def download_export(self, download_link: str, destination: Path) -> Path:
        from trading_max.infrastructure.durable_files import durable_directory

        parsed = urlparse(download_link)
        if parsed.scheme != "https" or not parsed.netloc:
            raise Trading212ExportError("export downloadLink must be an HTTPS URL")
        destination = destination.resolve()
        durable_directory(destination.parent)
        temporary = destination.with_suffix(destination.suffix + ".part")
        try:
            with self._http.stream(
                "GET", download_link, auth=None, follow_redirects=True
            ) as response:
                if response.is_error:
                    raise Trading212ExportError(self._error_message(response))
                with temporary.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
            if not temporary.read_bytes().strip():
                with temporary.open("w", newline="", encoding="utf-8") as handle:
                    csv.writer(handle).writerow(sorted(REQUIRED_EXPORT_COLUMNS))
            _publish_export(temporary, destination)
            return destination
        finally:
            if temporary.exists():
                temporary.unlink()

    def snapshot(self, *, include_pending_orders: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "fetched_at_utc": utc_iso(datetime.now(UTC)),
            "profile": self.credentials.profile,
            "environment": self.environment,
            "account_summary": self.account_summary(),
            "positions": self.positions(),
        }
        if include_pending_orders:
            payload["pending_orders"] = self.pending_orders()
        return payload


def _validated_export_rows(reader: csv.DictReader) -> Iterable[dict[str, str]]:
    columns = reader.fieldnames or []
    if not columns or any(not column for column in columns) or len(set(columns)) != len(columns):
        raise Trading212ExportSchemaError("CSV export has empty or duplicate column names")
    missing = REQUIRED_EXPORT_COLUMNS - set(columns)
    if missing and not CASH_EXPORT_COLUMNS.issubset(columns):
        raise Trading212ExportSchemaError(
            f"CSV export is missing required columns: {sorted(missing)}"
        )
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise Trading212ExportSchemaError("CSV export row does not match its header")
        if missing and row["Action"].strip().lower() not in CASH_ONLY_ACTIONS:
            raise Trading212ExportSchemaError(
                "CSV export contains a securities or unsupported action without its required columns"
            )
        yield row


def _nonempty_export_values(row: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in row.items() if value not in (None, "")}


DESCRIPTIVE_EXPORT_COLUMNS = ("Name", "Merchant name", "Merchant category")


def _transaction_export_values(row: Mapping[str, object]) -> dict[str, object]:
    """A broker label revision does not change an identified transaction.

    Preserve every economic/identity field, including unknown columns and notes.
    Unidentified rows still require the complete source row to agree.
    """
    values = _nonempty_export_values(row)
    if str(row.get("ID") or "").strip():
        for column in DESCRIPTIVE_EXPORT_COLUMNS:
            values.pop(column, None)
    return values


def inspect_export_csv(path: Path) -> dict[str, Any]:
    """Validate an official export and return non-sensitive file metadata."""

    try:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle, strict=True)
            columns = reader.fieldnames or []
            row_count = sum(1 for _ in _validated_export_rows(reader))
    except (UnicodeError, csv.Error) as exc:
        raise Trading212ExportSchemaError("CSV export is not valid UTF-8 CSV") from exc

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "columns": columns,
        "row_count": row_count,
        "sha256": digest.hexdigest(),
        "size_bytes": path.stat().st_size,
    }


def _publish_export(temporary: Path, destination: Path) -> None:
    from trading_max.infrastructure.durable_files import sync_directory

    inspect_export_csv(temporary)
    temporary.chmod(0o600)
    with temporary.open("rb+") as verified:
        os.fsync(verified.fileno())
    temporary.replace(destination)
    sync_directory(destination.parent, barrier=True)


def _raw_cash_currency(item: Mapping[str, Any]) -> str:
    value = item.get("currency")
    return "" if value is None else (value if isinstance(value, str) else repr(value))


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    from trading_max.infrastructure.durable_files import commit_bytes

    content = json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    commit_bytes(path, content.encode())


class ManagedAccountStore:
    """Private state store for one broker profile."""

    def __init__(self, profile: str, *, data_root: Path | None = None) -> None:
        from trading_max.infrastructure.durable_files import durable_directory

        self.profile = _profile_token(profile)
        self.data_root = (data_root or default_data_root()).expanduser().resolve()
        self.root = self.data_root / self.profile
        self.exports_dir = self.root / "exports"
        self.snapshots_dir = self.root / "snapshots"
        self.manifest_path = self.root / "latest_export.json"
        self.pending_path = self.root / "pending_export.json"
        self.partial_history_path = self.root / "partial_history.json"
        self.cash_transactions_path = self.root / "cash_transactions.json"
        self.live_cash_transactions_path = self.root / "live_cash_transactions.json"
        for path in (self.root, self.exports_dir, self.snapshots_dir):
            durable_directory(path)
            with suppress(OSError):
                path.chmod(0o700)

    def export_destination(self, *, report_id: int, start: date, end: date) -> Path:
        return self.exports_dir / (
            f"from_{start.isoformat()}_to_{end.isoformat()}_t212_{self.profile}_{report_id}.csv"
        )

    def consolidated_export_destination(
        self,
        *,
        report_id: int,
        start: date,
        end: date,
    ) -> Path:
        """Return the canonical path for a deduplicated multi-report ledger."""

        return self.exports_dir / (
            f"from_{start.isoformat()}_to_{end.isoformat()}_t212_"
            f"{self.profile}_{report_id}_consolidated.csv"
        )

    def write_snapshot(self, payload: Mapping[str, Any], *, intraday: bool = False) -> Path:
        timestamp = str(payload.get("fetched_at_utc", "")).replace(":", "").replace("-", "")
        if not timestamp:
            timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        suffix = "_live" if intraday else ""
        path = self.snapshots_dir / f"snapshot_{timestamp}{suffix}.json"
        _write_private_json(path, payload)
        return path

    def record_partial_history(self, environment: str, anchor: date, next_end: date) -> None:
        _write_private_json(
            self.partial_history_path,
            {
                "coverage": "partial",
                "environment": environment,
                "anchor": anchor.isoformat(),
                "next_end": next_end.isoformat(),
            },
        )

    def history_anchor(self, environment: str, start: date) -> date:
        try:
            partial = json.loads(self.partial_history_path.read_text(encoding="utf-8"))
            if partial["environment"] == environment:
                anchor = date.fromisoformat(partial["anchor"])
                if 0 < (start - anchor).days < 365:
                    return anchor
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            pass
        return start

    def _pending_path(self, window_end: date | None) -> Path:
        if window_end is None:
            return self.pending_path
        return self.root / f"pending_history_{window_end.isoformat()}.json"

    def save_pending(
        self,
        *,
        report_id: int,
        environment: str,
        time_from: datetime,
        time_to: datetime,
        window_end: date | None = None,
    ) -> None:
        _write_private_json(
            self._pending_path(window_end),
            {
                "schema_version": 1,
                "profile": self.profile,
                "environment": environment,
                "report_id": report_id,
                "time_from": utc_iso(time_from),
                "time_to": utc_iso(time_to),
            },
        )

    def matching_pending(
        self,
        *,
        environment: str,
        time_from: datetime,
        time_to: datetime,
        window_end: date | None = None,
    ) -> int | None:
        path = self._pending_path(window_end)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        expected = (
            payload.get("profile") == self.profile
            and payload.get("environment") == environment
            and payload.get("time_from") == utc_iso(time_from)
            and str(payload.get("time_to", ""))[:10] == utc_iso(time_to)[:10]
        )
        report_id = payload.get("report_id")
        return report_id if expected and isinstance(report_id, int) else None

    def clear_pending(self, *, window_end: date | None = None) -> None:
        path = self._pending_path(window_end)
        path.unlink(missing_ok=True)

    def read_cash_transactions(self) -> list[dict[str, Any]]:
        """Read the cached official cash-movement feed for this profile."""

        if not self.cash_transactions_path.is_file():
            return []
        try:
            payload = json.loads(self.cash_transactions_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise Trading212ExportError("invalid cached cash transaction history") from exc
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise Trading212ExportError("cached cash transaction history has invalid items")
        return items

    def write_cash_transactions(
        self,
        items: list[dict[str, Any]],
        *,
        observed_currencies: Mapping[str, Iterable[str]] | None = None,
    ) -> Path:
        """Persist a deduplicated, newest-first cash-movement feed."""

        observed: dict[str, set[str]] = {}
        if observed_currencies is not None:
            for reference, currencies in observed_currencies.items():
                observed.setdefault(reference, set()).update(currencies)
        deduplicated: dict[str, dict[str, Any]] = {}
        for item in items:
            reference = str(item.get("reference") or "").strip()
            if not reference:
                raise Trading212ExportError("cash transaction is missing its reference")
            if observed_currencies is not None:
                observed.setdefault(reference, set()).add(_raw_cash_currency(item))
            deduplicated[reference] = item
        ordered = sorted(
            deduplicated.values(),
            key=lambda item: str(item.get("dateTime") or ""),
            reverse=True,
        )
        ref_currencies = {
            ref: sorted(observed[ref])
            for ref, item in deduplicated.items()
            if ref in observed and observed[ref] != {_raw_cash_currency(item)}
        }
        payload: dict[str, Any] = {"schema_version": 1, "profile": self.profile, "items": ordered}
        if ref_currencies:
            payload["reference_currencies"] = ref_currencies
        _write_private_json(self.cash_transactions_path, payload)
        return self.cash_transactions_path

    def write_live_cash_transactions(
        self,
        *,
        fetched_at: datetime,
        items: list[dict[str, Any]],
        complete: bool,
    ) -> Path:
        """Keep the newest unledgered cash movements beside the live value.

        This sidecar is never part of the ledger: the official feed above and
        the CSV export remain the only reconciliation sources.
        """

        _write_private_json(
            self.live_cash_transactions_path,
            {
                "schema_version": 1,
                "profile": self.profile,
                "fetched_at": utc_iso(fetched_at),
                "complete": complete,
                "items": items,
            },
        )
        return self.live_cash_transactions_path

    def clear_live_cash_transactions(self) -> None:
        with suppress(OSError):
            self.live_cash_transactions_path.unlink(missing_ok=True)

    def register_export(
        self,
        *,
        path: Path,
        environment: str,
        report: Mapping[str, Any],
        account_summary: Mapping[str, Any],
        reconciliation: Mapping[str, Any] | ReconciliationResult,
    ) -> dict[str, Any]:
        path = path.resolve()
        try:
            relative_path = path.relative_to(self.data_root)
        except ValueError as exc:
            raise Trading212ExportError(
                "managed export must be stored below T212_DATA_DIR"
            ) from exc
        metadata = inspect_export_csv(path)
        reconciliation_payload = (
            reconciliation.model_dump(by_alias=True)
            if isinstance(reconciliation, ReconciliationResult)
            else dict(reconciliation)
        )
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "profile": self.profile,
            "environment": environment,
            "updated_at_utc": utc_iso(datetime.now(UTC)),
            "account": {
                "id": account_summary.get("id"),
                "currency": account_summary.get("currency"),
            },
            "report": {
                "report_id": report.get("reportId"),
                "component_report_ids": report.get("componentReportIds", []),
                "status": report.get("status"),
                "time_from": report.get("timeFrom"),
                "time_to": report.get("timeTo"),
                "data_included": report.get("dataIncluded"),
            },
            "csv": {"path": str(relative_path), **metadata},
            "reconciliation": reconciliation_payload,
        }
        _write_private_json(self.manifest_path, manifest)
        self.clear_pending()
        return manifest


def latest_export_metadata(profile: str, *, data_root: Path | None = None) -> dict[str, Any] | None:
    root = (data_root or default_data_root()).expanduser().resolve()
    manifest_path = root / _profile_token(profile) / "latest_export.json"
    if not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise Trading212ExportError(f"invalid manifest: {manifest_path}") from exc
    if payload.get("profile") != _profile_token(profile):
        raise Trading212ExportError(f"profile mismatch in manifest: {manifest_path}")
    return payload


def latest_export_path(profile: str, *, data_root: Path | None = None) -> Path | None:
    root = (data_root or default_data_root()).expanduser().resolve()
    payload = latest_export_metadata(profile, data_root=root)
    if payload is None:
        return None
    relative = payload.get("csv", {}).get("path")
    if not isinstance(relative, str) or not relative:
        raise Trading212ExportError("latest export manifest has no CSV path")
    path = (root / relative).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise Trading212ExportError("latest export path escapes T212_DATA_DIR") from exc
    if not path.is_file():
        raise FileNotFoundError(f"managed Trading 212 export is missing: {path}")
    return path


def latest_cash_transactions_path(
    profile: str,
    *,
    data_root: Path | None = None,
) -> Path | None:
    """Return the managed official cash-movement sidecar when available."""

    root = (data_root or default_data_root()).expanduser().resolve()
    path = (root / _profile_token(profile) / "cash_transactions.json").resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise Trading212ExportError("cash transaction path escapes T212_DATA_DIR") from exc
    return path if path.is_file() else None


def latest_live_cash_transactions(
    profile: str,
    *,
    data_root: Path | None = None,
) -> dict[str, Any] | None:
    """Return the live cash-movement sidecar written beside the latest value."""

    root = (data_root or default_data_root()).expanduser().resolve()
    path = (root / _profile_token(profile) / "live_cash_transactions.json").resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise Trading212ExportError("live cash transaction path escapes T212_DATA_DIR") from exc
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _required_broker_number(payload: object, field: str, *, context: str) -> Decimal:
    """Do not turn an absent broker observation into a zero-valued balance."""

    value = payload.get(field) if isinstance(payload, Mapping) else None
    if value is None or (isinstance(value, str) and not value.strip()):
        raise Trading212Error(f"{context}: missing broker numeric field {field!r}")
    return _decimal(value)


def _optional_cash_component(payload: object, field: str) -> Decimal:
    """Read a cash component the summary may omit; omission means none is held."""

    value = payload.get(field) if isinstance(payload, Mapping) else None
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal("0")
    return _decimal(value)


def _position_from_payload(payload: Mapping[str, Any]) -> BrokerPosition:
    instrument = payload.get("instrument") or {}
    wallet = payload.get("walletImpact") or {}
    if wallet.get("currency") not in (None, "", "GBP"):
        raise Trading212Error("position: wallet impact must be in GBP")
    broker_ticker = str(instrument.get("ticker") or "")
    ticker = broker_ticker
    if ticker.endswith("_US_EQ"):
        ticker = ticker.removesuffix("_US_EQ")
    elif ticker.endswith("l_EQ"):
        ticker = ticker.removesuffix("l_EQ").upper()
    return BrokerPosition(
        ticker=ticker,
        broker_ticker=broker_ticker,
        name=str(instrument.get("name") or ""),
        isin=str(instrument.get("isin") or ""),
        quantity=_required_broker_number(payload, "quantity", context="position"),
        current_price=_required_broker_number(payload, "currentPrice", context="position"),
        price_currency=str(instrument.get("currency") or ""),
        current_value_gbp=_required_broker_number(wallet, "currentValue", context="position"),
        total_cost_gbp=_required_broker_number(wallet, "totalCost", context="position"),
        unrealized_profit_loss_gbp=_required_broker_number(
            wallet, "unrealizedProfitLoss", context="position"
        ),
        fx_impact_gbp=wallet.get("fxImpact"),
        average_price_paid=payload.get("averagePricePaid"),
    )


def broker_snapshot_reconciliation(
    snapshot: BrokerSnapshot,
) -> BrokerSnapshotReconciliation:
    """Compare the two non-atomic Trading 212 valuation responses."""

    position_value = sum(
        (position.current_value_gbp for position in snapshot.positions),
        Decimal("0"),
    )
    account = snapshot.account
    cash = account.cash_total
    pie_cash_in_investments = (
        account.cash_in_pies
        if account.cash_in_pies > 0
        and cash == account.cash_available + account.cash_reserved_for_orders
        else Decimal("0")
    )
    position_check = reconcile_broker_balance(
        position_value,
        account.investments_value - pie_cash_in_investments,
        tolerance_basis=account.investments_value,
    )
    total_check = reconcile_broker_components(
        cash,
        account.investments_value,
        account.total_value,
    )
    return BrokerSnapshotReconciliation(
        position_value_gbp=position_value,
        investments_value_gbp=account.investments_value,
        pie_cash_in_investments_gbp=pie_cash_in_investments,
        position_delta_gbp=position_check.delta_gbp,
        position_tolerance_gbp=position_check.tolerance_gbp,
        account_total_delta_gbp=total_check.delta_gbp,
        account_total_tolerance_gbp=total_check.tolerance_gbp,
        positions_match_investments=position_check.within_tolerance,
        cash_plus_investments_matches_total=total_check.within_tolerance,
    )


def validate_broker_snapshot(
    snapshot: BrokerSnapshot,
    *,
    require_positions_match: bool = True,
) -> BrokerSnapshotReconciliation:
    """Validate the authoritative summary and optionally its position detail."""

    if snapshot.account.currency != "GBP":
        raise Trading212Error(f"{snapshot.profile}: expected GBP account currency")
    reconciliation = broker_snapshot_reconciliation(snapshot)
    checks = {
        "positions_match_investments": reconciliation.positions_match_investments,
        "cash_plus_investments_matches_total": (reconciliation.cash_plus_investments_matches_total),
    }
    failed = not reconciliation.cash_plus_investments_matches_total or (
        require_positions_match and not reconciliation.positions_match_investments
    )
    if failed:
        failed_checks = tuple(
            name
            for name, ok in checks.items()
            if not ok and (name != "positions_match_investments" or require_positions_match)
        )
        raise Trading212ReconciliationError(
            f"{snapshot.profile}: broker snapshot reconciliation failed: {checks}; "
            f"position_delta_gbp={reconciliation.position_delta_gbp}; "
            f"position_tolerance_gbp={reconciliation.position_tolerance_gbp}; "
            f"pie_cash_in_investments_gbp={reconciliation.pie_cash_in_investments_gbp}; "
            f"account_total_delta_gbp={reconciliation.account_total_delta_gbp}; "
            f"account_total_tolerance_gbp={reconciliation.account_total_tolerance_gbp}",
            failed_checks=failed_checks,
        )
    return reconciliation


def snapshot_from_payload(
    profile: str,
    environment: str,
    payload: Mapping[str, Any],
    *,
    require_positions_match: bool = True,
) -> BrokerSnapshot:
    summary = payload.get("account_summary") or {}
    currency = str(summary.get("currency") or "")
    if currency != "GBP":
        raise Trading212Error(f"{profile}: expected GBP account currency")
    account = BrokerAccountSummary(
        account_id=(str(summary["id"]) if summary.get("id") is not None else None),
        currency=currency,
        total_value=_required_broker_number(summary, "totalValue", context=profile),
        cash_available=_required_broker_number(
            summary.get("cash"), "availableToTrade", context=profile
        ),
        cash_reserved_for_orders=_optional_cash_component(summary.get("cash"), "reservedForOrders"),
        cash_in_pies=_optional_cash_component(summary.get("cash"), "inPies"),
        investments_value=_required_broker_number(
            summary.get("investments"), "currentValue", context=profile
        ),
        investments_cost=_required_broker_number(
            summary.get("investments"), "totalCost", context=profile
        ),
        realized_profit_loss=_required_broker_number(
            summary.get("investments"), "realizedProfitLoss", context=profile
        ),
        unrealized_profit_loss=_required_broker_number(
            summary.get("investments"), "unrealizedProfitLoss", context=profile
        ),
    )
    raw_positions = payload.get("positions")
    if not isinstance(raw_positions, list):
        raise Trading212Error(f"{profile}: broker positions payload was not a list")
    positions = [_position_from_payload(item) for item in raw_positions]
    snapshot = BrokerSnapshot(
        profile=profile,
        environment=environment,
        fetched_at=_utc(
            payload.get("fetched_at") or payload.get("fetched_at_utc") or datetime.now(UTC)
        ),
        account=account,
        positions=positions,
    )
    validate_broker_snapshot(
        snapshot,
        require_positions_match=require_positions_match,
    )
    return snapshot


def _quantity(value: object) -> Decimal:
    return _decimal(value)


def reconcile_positions(
    ledger_rows: Iterable[Mapping[str, object]],
    api_positions: Iterable[BrokerPosition | Mapping[str, object]],
    *,
    tolerance: Decimal = Decimal("0.0000001"),
    coverage: Literal[
        "complete",
        "incomplete",
        "unsupported_corporate_action",
    ] = "complete",
    coverage_note: str = "",
) -> ReconciliationResult:
    """Compare a deduplicated export ledger with live broker positions.

    ``coverage`` is deliberately explicit. A matching rolling export is not
    proof of a complete opening balance, and an unsupported corporate action
    must never be silently treated as a clean reconciliation.
    """

    unique_rows: dict[tuple[str, ...], Mapping[str, object]] = {}
    for row in ledger_rows:
        identifier = str(row.get("ID") or "").strip()
        key = (
            ("id", identifier)
            if identifier
            else (
                "row",
                str(row.get("Action") or ""),
                str(row.get("Time (UTC)") or ""),
                str(row.get("ISIN") or ""),
                str(row.get("Ticker") or ""),
                str(row.get("No. of shares") or ""),
                str(row.get("Total") or ""),
            )
        )
        previous = unique_rows.get(key)
        if previous is not None and _transaction_export_values(
            previous
        ) != _transaction_export_values(row):
            raise Trading212ExportSchemaError(f"conflicting transaction rows for {key[-1]}")
        unique_rows[key] = row

    ledger: dict[str, Decimal] = {}
    labels: dict[str, str] = {}
    for row in unique_rows.values():
        action = str(row.get("Action") or "").strip().lower()
        quantity = _quantity(row.get("No. of shares"))
        isin = str(row.get("ISIN") or "").strip().upper()
        ticker = str(row.get("Ticker") or "").strip().upper()
        identity = f"isin:{isin}" if isin else f"ticker:{ticker}"
        if identity.endswith(":") or not quantity:
            continue
        if "sell" in action or action == "stock split close":
            delta = -quantity
        elif "buy" in action or action == "stock split open":
            delta = quantity
        else:
            continue
        ledger[identity] = ledger.get(identity, Decimal("0")) + delta
        labels[identity] = ticker or isin

    actual: dict[str, Decimal] = {}
    for position in api_positions:
        if isinstance(position, BrokerPosition):
            isin = position.isin.upper()
            ticker = position.ticker.upper()
            quantity = position.quantity
        else:
            instrument = position.get("instrument") or {}
            isin = str(instrument.get("isin") or "").strip().upper()
            ticker = (
                str(instrument.get("shortName") or instrument.get("ticker") or "").strip().upper()
            )
            quantity = _quantity(position.get("quantity"))
        identity = f"isin:{isin}" if isin else f"ticker:{ticker}"
        if identity.endswith(":"):
            continue
        actual[identity] = actual.get(identity, Decimal("0")) + quantity
        labels[identity] = ticker or isin

    differences: list[ReconciliationDifference] = []
    for identity in sorted(set(ledger) | set(actual)):
        ledger_quantity = ledger.get(identity, Decimal("0"))
        api_quantity = actual.get(identity, Decimal("0"))
        if api_quantity == 0 and ledger_quantity < 0:
            continue
        delta = api_quantity - ledger_quantity
        if abs(delta) <= tolerance:
            continue
        differences.append(
            ReconciliationDifference(
                instrument=labels.get(identity, identity),
                identity=identity,
                ledger_quantity=ledger_quantity,
                api_quantity=api_quantity,
                delta=delta,
            )
        )
    status = (
        "unverified" if coverage != "complete" else "verified" if not differences else "mismatch"
    )
    if coverage != "complete":
        default_note = (
            "Reconciliation is unverified because the opening ledger coverage is incomplete."
            if coverage == "incomplete"
            else "Reconciliation is unverified because a corporate action is not "
            "supported by the covered ledger."
        )
        note = coverage_note.strip() or default_note
        if differences:
            note += " Live positions also differ from the covered ledger."
    else:
        note = (
            "CSV-derived quantities match the live positions endpoint."
            if not differences
            else "The ledger and live positions differ; inspect coverage or corporate actions."
        )
    return ReconciliationResult(
        status=status,
        coverage=coverage,
        checked_at=datetime.now(UTC),
        tolerance=tolerance,
        ledger_instruments=len([value for value in ledger.values() if value]),
        api_instruments=len(actual),
        differences=differences,
        note=note,
    )


def reconcile_csv_files(
    csv_paths: Path | Iterable[Path],
    api_positions: Iterable[BrokerPosition | Mapping[str, object]],
    *,
    coverage: Literal[
        "complete",
        "incomplete",
        "unsupported_corporate_action",
    ] = "complete",
    coverage_note: str = "",
) -> ReconciliationResult:
    paths = (csv_paths,) if isinstance(csv_paths, Path) else tuple(Path(p) for p in csv_paths)
    if not paths:
        raise Trading212Error("at least one Trading 212 export is required")
    rows: list[dict[str, str]] = []
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"missing Trading 212 export: {path}")
        with path.open(newline="", encoding="utf-8-sig") as handle:
            rows.extend(csv.DictReader(handle))
    return reconcile_positions(
        rows,
        api_positions,
        coverage=coverage,
        coverage_note=coverage_note,
    )


def merge_export_csv_files(
    csv_paths: Iterable[Path],
    destination: Path,
) -> Path:
    """Merge overlapping official exports into one private canonical ledger.

    Trading 212 limits each report to at most one year.  A complete local
    ledger therefore consists of multiple overlapping reports.  Immutable
    transaction IDs are the primary deduplication key; rows without an ID use
    their complete official-export row as the fallback identity.
    """

    paths = tuple(dict.fromkeys(Path(path).expanduser().resolve() for path in csv_paths))
    if not paths:
        raise Trading212ExportError("at least one Trading 212 export is required")

    columns: list[str] = []
    rows_by_key: dict[tuple[str, ...], dict[str, str]] = {}
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"missing Trading 212 export: {path}")
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle, strict=True)
            fieldnames = reader.fieldnames or []
            for column in fieldnames:
                if column not in columns:
                    columns.append(column)
            for row in _validated_export_rows(reader):
                identifier = str(row.get("ID") or "").strip()
                key = (
                    ("id", identifier)
                    if identifier
                    else (
                        "row",
                        *(
                            f"{column}={value}"
                            for column, value in sorted(_nonempty_export_values(row).items())
                        ),
                    )
                )
                normalized = {str(column): str(value or "") for column, value in row.items()}
                previous = rows_by_key.get(key)
                if previous is not None and _transaction_export_values(
                    previous
                ) != _transaction_export_values(normalized):
                    raise Trading212ExportSchemaError(
                        f"conflicting transaction rows for export identity {key[-1]}"
                    )
                rows_by_key[key] = normalized

    from trading_max.infrastructure.durable_files import durable_directory

    destination = destination.expanduser().resolve()
    durable_directory(destination.parent)
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    ordered_rows = sorted(
        rows_by_key.values(),
        key=lambda row: (str(row.get("Time (UTC)") or ""), str(row.get("ID") or "")),
    )
    try:
        with temporary.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(ordered_rows)
        _publish_export(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return destination


__all__ = [
    "API_BASE_URLS",
    "BrokerAccountSummary",
    "BrokerPosition",
    "BrokerSnapshot",
    "BrokerSnapshotReconciliation",
    "ManagedAccountStore",
    "ReconciliationDifference",
    "ReconciliationResult",
    "Trading212Client",
    "Trading212Credentials",
    "Trading212CredentialsError",
    "Trading212Error",
    "Trading212ExportError",
    "Trading212ReconciliationError",
    "broker_snapshot_reconciliation",
    "default_data_root",
    "export_window",
    "inspect_export_csv",
    "latest_cash_transactions_path",
    "latest_export_metadata",
    "latest_export_path",
    "latest_live_cash_transactions",
    "merge_export_csv_files",
    "reconcile_csv_files",
    "reconcile_positions",
    "snapshot_from_payload",
    "utc_iso",
    "validate_broker_snapshot",
]
