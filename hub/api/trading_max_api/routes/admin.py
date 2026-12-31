"""Versioned read-only admin routes for OVH operational monitoring."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from trading_max.diagnostics import (
    AdminErrorCode,
    AdminErrorDetail,
    AdminErrorResponse,
    AdminIssuesResponse,
    AdminStateResponse,
    CursorExpiredError,
    CursorInvalidError,
    DiagnosticsUnavailableError,
)

from ..storage_observation import data_volume
from .dependencies import app_service

router = APIRouter(prefix="/admin/v1", tags=["admin"])

_ADMIN_BEARER_SCHEME = HTTPBearer(
    scheme_name="AdminBearerAuth",
    bearerFormat="tmadm_<id>.<secret>",
    description="Hub-local read-only admin bearer credential for OVH monitoring.",
    auto_error=False,
)

_BROWSER_SESSION_HEADERS = (
    "cookie",
    "origin",
    "sec-fetch-site",
    "sec-fetch-mode",
)


def _admin_http_error(
    status_code: int,
    code: AdminErrorCode,
    *,
    resync_required: bool = False,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    detail = AdminErrorDetail(code=code, resync_required=resync_required).model_dump(
        mode="json",
        by_alias=True,
    )
    response_headers = {"Cache-Control": "private, no-store"}
    if headers:
        response_headers.update(headers)
    return HTTPException(status_code=status_code, detail=detail, headers=response_headers)


def has_browser_session_headers(request: Request) -> bool:
    return any(request.headers.get(header) is not None for header in _BROWSER_SESSION_HEADERS)


def require_admin_auth(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(_ADMIN_BEARER_SCHEME),
    ] = None,
) -> None:
    """Authenticate OVH-only read-only admin credentials, rejecting all product sessions."""

    if has_browser_session_headers(request):
        raise _admin_http_error(
            status.HTTP_403_FORBIDDEN,
            "admin_browser_access_forbidden",
        )
    token = credentials.credentials.strip() if credentials is not None else ""
    if credentials is None or credentials.scheme.lower() != "bearer" or not token:
        raise _admin_http_error(
            status.HTTP_401_UNAUTHORIZED,
            "admin_auth_required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    settings = app_service(request, "settings")
    if settings.api_token is not None and hmac.compare_digest(token, settings.api_token):
        raise _admin_http_error(
            status.HTTP_401_UNAUTHORIZED,
            "admin_credential_invalid",
            headers={"WWW-Authenticate": "Bearer"},
        )
    diagnostics_store = app_service(request, "diagnostics_store")
    try:
        verdict = diagnostics_store.verify_credential(token)
    except DiagnosticsUnavailableError:
        raise _admin_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "diagnostics_unavailable",
        ) from None
    if verdict == "valid":
        return
    if verdict == "revoked":
        raise _admin_http_error(
            status.HTTP_401_UNAUTHORIZED,
            "admin_credential_revoked",
            headers={"WWW-Authenticate": "Bearer"},
        )
    raise _admin_http_error(
        status.HTTP_401_UNAUTHORIZED,
        "admin_credential_invalid",
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.get(
    "/state",
    response_model=AdminStateResponse,
    dependencies=[Depends(require_admin_auth)],
    responses={
        401: {"model": AdminErrorResponse},
        403: {"model": AdminErrorResponse},
        405: {"model": AdminErrorResponse},
        503: {"model": AdminErrorResponse},
    },
)
def admin_state(request: Request, response: Response) -> AdminStateResponse:
    """Return active Hub issues, evaluation freshness, protection and storage observations."""

    response.headers["Cache-Control"] = "private, no-store"
    diagnostics_store = app_service(request, "diagnostics_store")
    try:
        state = diagnostics_store.read_state()
        diagnostics = app_service(request, "diagnostics")
        return state.model_copy(
            update={
                "performance": app_service(request, "performance").snapshot(
                    diagnostics_store.data_root
                ),
                "data_volume": data_volume(diagnostics_store.data_root),
                "installation_size": diagnostics.installation.latest,
                "recovery_point_age_seconds": diagnostics.recovery_point_age_seconds(state),
            }
        )
    except DiagnosticsUnavailableError:
        raise _admin_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "diagnostics_unavailable",
        ) from None


@router.get(
    "/issues",
    response_model=AdminIssuesResponse,
    dependencies=[Depends(require_admin_auth)],
    responses={
        400: {"model": AdminErrorResponse},
        401: {"model": AdminErrorResponse},
        403: {"model": AdminErrorResponse},
        405: {"model": AdminErrorResponse},
        410: {"model": AdminErrorResponse},
        503: {"model": AdminErrorResponse},
    },
)
def admin_issues(
    request: Request,
    response: Response,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> AdminIssuesResponse:
    """Return incremental cursor-paginated Hub diagnostic issue records."""

    response.headers["Cache-Control"] = "private, no-store"
    diagnostics_store = app_service(request, "diagnostics_store")
    try:
        return diagnostics_store.read_issues(cursor=cursor, limit=limit)
    except CursorInvalidError:
        raise _admin_http_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_cursor",
            resync_required=True,
        ) from None
    except CursorExpiredError:
        raise _admin_http_error(
            status.HTTP_410_GONE,
            "cursor_expired",
            resync_required=True,
        ) from None
    except DiagnosticsUnavailableError:
        raise _admin_http_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "diagnostics_unavailable",
        ) from None


__all__ = ["has_browser_session_headers", "require_admin_auth", "router"]
