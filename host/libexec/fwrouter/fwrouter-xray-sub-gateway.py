#!/usr/bin/env python3
from __future__ import annotations

import http.client
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LISTEN_HOST = "172.18.0.1"
LISTEN_PORT = 5055

UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 5000

PASSTHROUGH_HEADERS = {
    "content-type",
    "subscription-userinfo",
    "profile-title",
    "profile-update-interval",
    "cache-control",
}

PUBLIC_SUB_RE = re.compile(r"/s/[A-Za-z0-9][A-Za-z0-9._~-]{0,127}")


def _resolve_upstream_path(raw_path: str) -> str | None:
    parsed = urlsplit(raw_path)
    if not PUBLIC_SUB_RE.fullmatch(parsed.path):
        return None
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


class Handler(BaseHTTPRequestHandler):
    server_version = "FWRouterXraySubGateway/1.0"
    upstream_timeout = 180

    def _write_safe_log(self, event: str, status: object = "-") -> None:
        method = getattr(self, "command", "")
        if method not in {
            "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"
        }:
            method = "OTHER"

        status_text = str(status)
        if not re.fullmatch(r"[1-5][0-9]{2}", status_text):
            status_text = "-"

        sys.stderr.write(
            "%s %s method=%s status=%s\n"
            % (self.log_date_time_string(), event, method, status_text)
        )

    def log_request(self, code: object = "-", size: object = "-") -> None:
        self._write_safe_log("access", code)

    def log_message(self, fmt: str, *args: object) -> None:
        self._write_safe_log("message")

    def log_error(self, fmt: str, *args: object) -> None:
        self._write_safe_log("error", getattr(self, "_safe_error_status", "-"))

    def send_error(
        self,
        code: int,
        message: str | None = None,
        explain: str | None = None,
    ) -> None:
        self._safe_error_status = code
        try:
            super().send_error(code, message, explain)
        finally:
            self._safe_error_status = "-"

    def do_HEAD(self) -> None:
        self._proxy(send_body=False)

    def do_GET(self) -> None:
        self._proxy(send_body=True)

    def _proxy(self, *, send_body: bool) -> None:
        upstream_path = _resolve_upstream_path(self.path)
        if upstream_path is None:
            self.send_response(404)
            self.end_headers()
            return

        headers = {
            "Host": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
            "User-Agent": self.headers.get("User-Agent", ""),
            "Accept": self.headers.get("Accept", "*/*"),
            "X-Forwarded-Host": self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host", ""),
            "X-Forwarded-Proto": self.headers.get("X-Forwarded-Proto")
            or "https",
            "X-Forwarded-For": self.headers.get("X-Forwarded-For")
            or self.client_address[0],
        }

        try:
            conn = http.client.HTTPConnection(
                UPSTREAM_HOST, UPSTREAM_PORT, timeout=self.upstream_timeout
            )
            conn.request("GET", upstream_path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
        except Exception:
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if send_body:
                self.wfile.write(b"upstream unavailable\n")
            return
        finally:
            try:
                conn.close()
            except Exception:
                pass

        self.send_response(resp.status)

        for key, value in resp.getheaders():
            lower = key.lower()
            if lower in PASSTHROUGH_HEADERS:
                self.send_header(key, value)

        self.end_headers()

        if send_body:
            self.wfile.write(body)


def main() -> None:
    httpd = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
