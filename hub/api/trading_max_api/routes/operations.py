"""Expose refresh jobs, schedules, logs, and lightweight alert operations."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from trading_max.credentials import CredentialReadTimeout, CredentialStoreLocked

from ..job_errors import JobConflict
from ..models import (
    AlertMonitorState,
    JobList,
    JobOutcomes,
    JobRecord,
    RefreshAttention,
    RefreshRequest,
    RefreshState,
)
from .dependencies import OPTIONAL_EMPTY_BODY, app_service, require_write_auth

router = APIRouter(tags=["operations"])


@router.get("/v1/alerts/status", response_model=AlertMonitorState)
def alert_monitor_status(request: Request) -> AlertMonitorState:
    return AlertMonitorState.model_validate(
        app_service(request, "alert_monitor").status(),
    )


@router.post(
    "/v1/alerts/refresh",
    openapi_extra=OPTIONAL_EMPTY_BODY,
    response_model=AlertMonitorState,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_write_auth)],
)
def refresh_alerts(request: Request) -> AlertMonitorState:
    return AlertMonitorState.model_validate(
        app_service(request, "alert_monitor").run_once(force=True),
    )


@router.get("/v1/jobs", response_model=JobList)
def list_jobs(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> JobList:
    jobs = app_service(request, "jobs")
    return JobList(jobs=jobs.list(limit=limit), latest_terminal_jobs=jobs.latest_terminal_jobs())


@router.get("/v1/jobs/outcomes", response_model=JobOutcomes)
def job_outcomes(
    request: Request,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
) -> JobOutcomes:
    since = datetime.now(UTC) - timedelta(days=days)
    return JobOutcomes.model_validate(app_service(request, "jobs").outcomes(since))


@router.get("/v1/jobs/{job_id}", response_model=JobRecord)
def get_job(job_id: str, request: Request) -> JobRecord:
    try:
        return app_service(request, "jobs").get(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get(
    "/v1/job-history/{job_id}",
    response_model=JobRecord,
    responses={404: {"description": "Task is absent from public update history"}},
)
def get_history_job(
    job_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")],
    request: Request,
) -> JobRecord:
    """Resolve a user-visible refresh task by ID."""
    try:
        return app_service(request, "jobs").get(job_id, include_system=False)
    except FileNotFoundError:
        raise HTTPException(404, detail={"code": "job_history_not_found"}) from None


@router.post(
    "/v1/jobs/{job_id}/cancel",
    openapi_extra=OPTIONAL_EMPTY_BODY,
    response_model=JobRecord,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_write_auth)],
)
def cancel_job(job_id: str, request: Request) -> JobRecord:
    jobs = app_service(request, "jobs")
    cancel = getattr(jobs, "cancel", None)
    if cancel is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="durable job cancellation is not enabled",
        )
    try:
        return cancel(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/v1/jobs/{job_id}/log", response_class=PlainTextResponse)
def job_log(job_id: str, request: Request) -> str:
    try:
        return app_service(request, "jobs").log(job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/v1/refresh-state", response_model=RefreshState)
def refresh_state(request: Request) -> RefreshState:
    jobs = app_service(request, "jobs")
    latest_full, latest_intraday = jobs.latest_refreshes()
    recent = jobs.list(limit=1)
    live_schedule = app_service(request, "intraday_scheduler").status()
    research_schedule = app_service(request, "scheduler").status()
    return RefreshState(
        active_job_id=jobs.active_job_id,
        latest_job=recent[0] if recent else None,
        latest_full_job=latest_full,
        latest_intraday_job=latest_intraday,
        nightly=research_schedule,
        intraday=live_schedule,
        live=live_schedule,
        performance=app_service(request, "performance_scheduler").status(),
        research=research_schedule,
        alerts=AlertMonitorState.model_validate(
            app_service(request, "alert_monitor").status(),
        ),
        sectors=app_service(request, "sector_monitor").status(),
    )


@router.get("/v1/refresh-attention", response_model=RefreshAttention)
def refresh_attention(request: Request) -> RefreshAttention:
    """Small, live overview signal independent of snapshot freshness."""
    return app_service(request, "jobs").refresh_attention()


@router.post(
    "/v1/jobs/refresh",
    response_model=JobRecord,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_write_auth)],
)
def refresh(request_body: RefreshRequest, request: Request) -> JobRecord:
    try:
        job = app_service(request, "jobs").submit(
            request_body.scope,
            skip_sync=request_body.skip_sync,
            tickers=request_body.tickers,
            trigger="on_demand",
        )
        request.state.request_id = job.job_id
        return job
    except (CredentialReadTimeout, CredentialStoreLocked) as exc:
        raise HTTPException(status_code=503, detail={"code": exc.code}) from exc
    except JobConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class BrowserEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    route: Literal[
        "/",
        "/account-analysis",
        "/analytics",
        "/holdings",
        "/health",
        "/research",
        "/review",
        "/sectors",
        "/settings",
        "/other",
    ]
    version: str = Field(pattern=r"^[0-9]{1,3}[.][0-9]{1,3}[.][0-9]{1,4}$")
    code: Literal["script_error", "promise_error", "LCP", "INP", "CLS"]
    value: int = Field(ge=0, le=600000)


@router.post(
    "/v1/browser-events", dependencies=[Depends(require_write_auth)], include_in_schema=False
)
async def browser_event(request: Request) -> Response:
    raw = await request.body()
    try:
        event = BrowserEvent.model_validate_json(raw)
    except ValidationError:
        return Response(status_code=400)
    logging.getLogger("trading-max-api").info(
        "browser event",
        extra={
            "caller": "browser",
            "request_id": request.state.request_id,
            "web_route": event.route,
            "app_version": event.version,
            "error_code": event.code,
            **(
                {"layout_shift_milli": event.value}
                if event.code == "CLS"
                else {"duration_ms": event.value}
            ),
        },
    )
    return Response(status_code=204)
