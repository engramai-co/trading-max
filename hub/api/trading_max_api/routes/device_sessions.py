"""Issue, validate and revoke Hub device sessions."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from trading_max.infrastructure.read_probe import valid_probe

from ..models import ApiModel

router = APIRouter(prefix="/v1/device-sessions")
bearer = HTTPBearer(scheme_name="DeviceSession", auto_error=False)
SESSION_SECONDS = 90 * 86400


class DeviceIdentity(ApiModel):
    client: Literal["ios", "web"]
    label: str = Field(min_length=1, max_length=80)


class DeviceRegistration(DeviceIdentity, extra="forbid"):
    pass


class DeviceSession(DeviceIdentity):
    id: str
    created_at: datetime
    expires_at: datetime


class IssuedSession(DeviceSession):
    token: str


class ActiveSessions(ApiModel):
    current_id: str
    sessions: list[DeviceSession]


@contextmanager
def session_db(request: Request, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    path = request.app.state.settings.data_root / "trading_max.db"
    try:
        with (
            closing(
                sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=0.25)
            ) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA fullfsync=ON")
                db.execute("BEGIN IMMEDIATE")
            yield db
    except sqlite3.Error as exc:
        raise HTTPException(503, "device sessions unavailable") from exc


def require_enrollment(request: Request) -> None:
    origin = request.headers.get("origin")
    site = request.headers.get("sec-fetch-site")
    if (
        origin is not None and origin not in request.app.state.settings.allowed_origins
    ) or site not in {None, "same-origin", "none"}:
        raise HTTPException(403, "cross-site enrollment forbidden")


BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def require_session(
    request: Request,
    credentials: BearerCredentials,
) -> str:
    if credentials:
        digest = hashlib.sha256(credentials.credentials.encode()).digest()
        with session_db(request) as db:
            row = db.execute(
                "SELECT id FROM device_sessions WHERE token_sha256 = ? AND revoked_at IS NULL AND expires_at > ?",
                (digest, int(time.time())),
            ).fetchone()
        if row:
            return row["id"]
    raise HTTPException(
        401, "valid device session required", headers={"WWW-Authenticate": "Bearer"}
    )


def require_product_session(request: Request, credentials: BearerCredentials) -> None:
    if request.url.path in {"/health", "/ready"}:
        return
    if (
        request.method == "GET"
        and (request.url.path, request.url.query)
        in {
            ("/v1/dashboard", ""),
            ("/v1/research/status", ""),
            ("/v1/snapshots/latest", ""),
            ("/v1/dashboard/lens/overview", "detail=summary"),
            ("/v2/dashboard/lens/overview", "detail=summary"),
        }
        and credentials
        and valid_probe(request.app.state.settings.api_token, credentials.credentials)
    ):
        return
    request.state.device_session_id = require_session(request, credentials)


async def require_marked_session(request: Request) -> None:
    if request.headers.get("x-trading-max-session") in {"web", "ios"}:
        await run_in_threadpool(require_product_session, request, await bearer(request))


@router.post(
    "", status_code=201, dependencies=[Depends(require_enrollment)], responses={403: {}, 503: {}}
)
def enroll_device(request: Request, body: DeviceRegistration, response: Response) -> IssuedSession:
    token = secrets.token_urlsafe(32)
    session_id = str(uuid4())
    now = int(time.time())
    expires = now + SESSION_SECONDS
    with session_db(request, write=True) as db:
        db.execute(
            "INSERT INTO device_sessions (id, client, label, token_sha256, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                session_id,
                body.client,
                body.label,
                hashlib.sha256(token.encode()).digest(),
                now,
                expires,
            ),
        )
    request.app.state.settings_repository.record_change("device_enrolled")
    response.headers["Cache-Control"] = "private, no-store"
    return IssuedSession.model_validate(
        dict(body.model_dump(), id=session_id, created_at=now, expires_at=expires, token=token)
    )


@router.get("", responses={401: {}, 503: {}})
def active_sessions(
    request: Request, response: Response, current_id: Annotated[str, Depends(require_session)]
) -> ActiveSessions:
    with session_db(request) as db:
        rows = db.execute(
            "SELECT id, client, label, created_at, expires_at FROM device_sessions WHERE revoked_at IS NULL AND expires_at > ? ORDER BY created_at DESC, id",
            (int(time.time()),),
        ).fetchall()
    response.headers["Cache-Control"] = "private, no-store"
    return ActiveSessions(
        current_id=current_id, sessions=[DeviceSession.model_validate(dict(row)) for row in rows]
    )


@router.delete(
    "/{session_id}",
    status_code=204,
    dependencies=[Depends(require_session)],
    responses={401: {}, 503: {}},
)
def revoke_session(request: Request, session_id: str) -> None:
    with session_db(request, write=True) as db:
        updated = db.execute(
            "UPDATE device_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (int(time.time()), session_id),
        )
    if updated.rowcount:
        request.app.state.settings_repository.record_change("device_revoked")
