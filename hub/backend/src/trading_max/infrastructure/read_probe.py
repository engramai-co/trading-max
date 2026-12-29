"""Issue and check short-lived read-only deployment credentials."""

from __future__ import annotations

import hmac
import re
import shlex
import time
from pathlib import Path


def make_probe(secret: str, issued: int | None = None) -> str:
    timestamp = int(time.time()) if issued is None else issued
    message = f"deployment-read-v1.{timestamp}"
    return message + "." + hmac.digest(secret.encode(), message.encode(), "sha256").hex()


def valid_probe(secret: str | None, credential: str) -> bool:
    if not secret or not re.fullmatch(r"deployment-read-v1\.[0-9]{10}\.[a-f0-9]{64}", credential):
        return False
    issued = int(credential.split(".")[1])
    return 0 <= time.time() - issued < 300 and hmac.compare_digest(
        credential, make_probe(secret, issued)
    )


def deployment_probe(state: Path) -> str:
    env = state / "secrets/trading_max.env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "TRADING_MAX_API_TOKEN":
                parts = shlex.split(value)
                if parts and parts[0]:
                    return make_probe(parts[0])
    return ""
