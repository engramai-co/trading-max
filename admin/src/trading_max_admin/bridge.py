"""Loopback-only Serve target for the two read-only Mac diagnostics routes."""

import gzip
import http.client
import os
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .transport import allowed_path, body


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass

    def do_GET(self):
        sources = os.environ["PROBE_IPS"].split(",")
        auth = self.headers.get("Authorization", "")
        if (
            self.headers.get("X-Forwarded-For", "") not in sources
            or self.headers.get("X-Forwarded-Proto") != "https"
            or "Tailscale-Funnel-Request" in self.headers
            or any(
                key in self.headers
                for key in ("Cookie", "Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode")
            )
        ):
            self.send_error(403)
            return
        if not allowed_path(self.path):
            self.send_error(404)
            return
        if not auth.startswith("Bearer ") or len(auth) > 256:
            self.send_error(401)
            return
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", 8421, timeout=4)) as conn:
                conn.request("GET", self.path, headers={"Authorization": auth})
                response = conn.getresponse()
                data = body(response) if response.status == 200 else b""
        except (OSError, ValueError, http.client.HTTPException):
            self.send_error(502)
            return
        self.send_response(response.status)
        if data and "gzip" in self.headers.get("Accept-Encoding", "").split(","):
            data = gzip.compress(data)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18421), Handler).serve_forever()
