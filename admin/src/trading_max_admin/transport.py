"""Bounded HTTP reads for the diagnostics contract and optional external checks."""

import gzip
import http.client
import io
import json
import os
import re
from contextlib import closing
from pathlib import Path
from typing import Any

MAX_BODY = 2 * 1024 * 1024
CURSOR = r"v1\.[a-f0-9]{32}\.(?:c\.)?(?:0|[1-9][0-9]{0,18})"
STATE = "/admin/v1/state"
ISSUES = "/admin/v1/issues?limit=500"


class Unavailable(Exception):
    """Only fixed, public failure categories leave the transport."""


class Expired(Exception):
    """The Hub no longer retains the supplied cursor."""


def credential(name: str) -> str:
    value = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / name).read_text().strip()
    if not value or not value.isascii() or not value.isprintable():
        raise ValueError
    return value


def allowed_path(path: str) -> bool:
    return path in (STATE, ISSUES) or bool(
        re.fullmatch(re.escape(ISSUES + "&cursor=") + CURSOR, path)
    )


def body(response: http.client.HTTPResponse) -> bytes:
    raw = response.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError
    encoding = response.getheader("Content-Encoding", "identity").lower()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
            raw = stream.read(MAX_BODY + 1)
    elif encoding != "identity":
        raise ValueError
    if len(raw) > MAX_BODY:
        raise ValueError
    return raw


def read_hub(path: str) -> dict[str, Any]:
    if not allowed_path(path):
        raise ValueError
    headers = {"Authorization": "Bearer " + credential("hub"), "Accept-Encoding": "gzip"}
    with closing(http.client.HTTPSConnection(os.environ["HUB_HOST"], 8443, timeout=6)) as conn:
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        if response.status == 410 and path.startswith(ISSUES):
            raise Expired
        if response.status in (401, 403):
            raise Unavailable("auth")
        if response.status != 200:
            raise Unavailable("service")
        data = json.loads(body(response))
        if not isinstance(data, dict):
            raise ValueError
        return data


def heartbeat(name: str, success: bool) -> None:
    try:
        url = credential(name)
    except FileNotFoundError:
        return
    prefix = "https://hc-ping.com/"
    if not url.startswith(prefix) or not re.fullmatch(
        r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", url[len(prefix) :]
    ):
        raise ValueError
    path = "/" + url[len(prefix) :] + ("" if success else "/fail")
    with closing(http.client.HTTPSConnection("hc-ping.com", timeout=5)) as conn:
        conn.request("POST", path, body=b"")
        if conn.getresponse().status != 200:
            raise Unavailable("heartbeat")
