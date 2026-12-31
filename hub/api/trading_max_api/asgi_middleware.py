"""ASGI lifespan failure redaction and write body limits."""

from __future__ import annotations

from fastapi.responses import JSONResponse, Response
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from trading_max.ingestion.cfd_imports import MAX_CFD_IMPORT_BYTES

from .logging_setup import format_lifespan_failure_message


class _SafeLifespanMiddleware:
    """Replace raw tracebacks in ASGI lifespan failure messages with a safe fixed summary."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "lifespan":
            await self.app(scope, receive, send)
            return

        async def safe_send(message: Message) -> None:
            msg_type = message.get("type")
            if msg_type in {"lifespan.startup.failed", "lifespan.shutdown.failed"}:
                phase = "shutdown" if msg_type == "lifespan.shutdown.failed" else "startup"
                raw_text = message.get("message")
                safe_text = format_lifespan_failure_message(
                    phase, raw_text if isinstance(raw_text, str) else None
                )
                await send({"type": msg_type, "message": safe_text})
                return
            await send(message)

        await self.app(scope, receive, safe_send)


_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CFD_IMPORT_PATH = "/v1/imports/trading212/cfd"


class _RequestBodyLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _WRITE_METHODS:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        path = request.url.path
        limit = 512 if path == "/v1/browser-events" else MAX_CFD_IMPORT_BYTES

        def too_large() -> Response:
            if path == "/v1/browser-events":
                return Response(status_code=413)
            if path == _CFD_IMPORT_PATH:
                return JSONResponse(
                    {
                        "detail": {
                            "code": "cfd_import_too_large",
                            "message": "the CFD CSV exceeds the 1 MB import limit",
                        }
                    },
                    status_code=413,
                )
            return JSONResponse(
                {
                    "code": "request_body_too_large",
                    "message": f"request body exceeds the {limit} byte limit",
                },
                status_code=413,
            )

        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            await JSONResponse(
                {"code": "invalid_content_length", "message": "invalid request content length"},
                status_code=400,
            )(scope, receive, send)
            return
        if declared > limit:
            await too_large()(scope, receive, send)
            return

        body: bytearray | None = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                await Response(status_code=499)(scope, receive, send)
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                await too_large()(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        async def replay() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            content = bytes(body)
            body = None
            return {"type": "http.request", "body": content}

        await self.app(scope, replay, send)
