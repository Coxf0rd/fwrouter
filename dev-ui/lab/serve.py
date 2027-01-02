#!/usr/bin/env python3
"""Local, synthetic-only server for FWRouter UI. Python standard library only."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import sqlite3
from urllib.parse import unquote, urlsplit
from backend import Backend, RPC_METHODS, Rejected, failed
from seed import connect, create, js, verify

LAB = Path(__file__).resolve().parent
SITE = LAB.parent
DB_NAME = "fwrouter-test.db"
SCRIPT = '<link rel="stylesheet" href="./lab/demo.css"><script src="./lab/bridge.js"></script>'


class Handler(BaseHTTPRequestHandler):
    server_version = "FWRouter-Lab/1"

    def send(self, status, data, kind="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def json(self, status, data):
        self.send(status, js(data).encode())

    def get(self):
        path = unquote(urlsplit(self.path).path)
        if path in ("/", "/index.html"):
            html = (
                (SITE / "index.html")
                .read_text(encoding="utf-8")
                .replace('<script type="module"', SCRIPT + '<script type="module"', 1)
            )
            return self.send(200, html.encode(), "text/html; charset=utf-8")
        if path == "/lab/manifest.json":
            return self.json(200, {"methods": list(RPC_METHODS)})
        if path in ("/lab/bridge.js", "/lab/demo.css") or (
            path.startswith("/static/") and ".." not in Path(path).parts
        ):
            p = (SITE / path.lstrip("/")).resolve()
            if p.is_file() and p.is_relative_to(SITE):
                return self.send(
                    200,
                    p.read_bytes(),
                    mimetypes.guess_type(p.name)[0] or "application/octet-stream",
                )
        self.json(404, {"error": "Not found"})

    do_GET = get
    do_HEAD = get

    def do_POST(self):
        if urlsplit(self.path).path != "/lab/rpc":
            return self.json(404, {"error": "Not found"})
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        # Same-origin browser requests only. The header also prevents simple cross-site form posts.
        if (
            self.headers.get("X-FWRouter-Lab") != "1"
            or (origin and urlsplit(origin).netloc != host)
            or site == "cross-site"
        ):
            return self.json(403, {"error": "Same-origin lab requests only"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if (
                n <= 0
                or n > 65536
                or self.headers.get_content_type() != "application/json"
            ):
                raise ValueError
            data = json.loads(self.rfile.read(n))
            method = data["method"]
            args = data["args"]
            if (
                method not in RPC_METHODS
                or not isinstance(args, list)
                or len(args) != RPC_METHODS[method]
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError, UnicodeError):
            return self.json(400, {"error": "Invalid lab request"})
        try:
            with closing(connect(self.server.db_path)) as db:
                verify(db)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    backend = Backend(db)
                    backend.finalize_due()
                    db.execute("SAVEPOINT request")
                    try:
                        result = getattr(backend, method)(*args)
                    except (
                        Rejected,
                        AttributeError,
                        TypeError,
                        OverflowError,
                        ValueError,
                        sqlite3.IntegrityError,
                    ) as e:
                        db.execute("ROLLBACK TO request")
                        result = failed(
                            str(e)
                            if isinstance(e, Rejected)
                            else "Некорректные параметры тестовой операции."
                        )
                    finally:
                        db.execute("RELEASE request")
            self.json(200, result)
        except (ValueError, sqlite3.Error):
            self.json(503, {"error": "Synthetic database unavailable"})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument(
        "--data-dir",
        type=Path,
        default=LAB / "data",
        help="Directory for fwrouter-test.db (never fwrouter.db)",
    )
    ap.add_argument("--init-only", action="store_true")
    ap.add_argument(
        "--reset",
        action="store_true",
        help="Replace only a verified synthetic v1 fixture",
    )
    ap.add_argument(
        "--anchor", help="Report end date (YYYY-MM-DD UTC), used only at creation"
    )
    args = ap.parse_args()
    folder = args.data_dir.expanduser().resolve()
    path = folder / DB_NAME
    if path.is_symlink() or (
        path.exists() and (not path.is_file() or path.stat().st_nlink != 1)
    ):
        ap.error("Refusing non-regular or linked database")
    try:
        anchor = (
            datetime.strptime(args.anchor, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            if args.anchor
            else None
        )
        if path.exists():
            with closing(connect(path)) as db:
                verify(db)
            if args.reset:
                path.unlink()
        if not path.exists():
            create(path, anchor)
    except (ValueError, sqlite3.Error, OSError) as e:
        ap.error(str(e))
    if args.init_only:
        print(path)
        return
    with ThreadingHTTPServer((args.host, args.port), Handler) as srv:
        srv.db_path = path
        print(
            f"FWRouter LAB only · http://{args.host}:{args.port} · {path}", flush=True
        )
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
