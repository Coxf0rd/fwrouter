"""One disposable browser, an authoritative loopback DoH stub and no upstream DNS."""
from __future__ import annotations

import base64
import ctypes
import hashlib
import http.server
import json
import os
from pathlib import Path
import ssl
import struct
import subprocess
import sys
import tempfile
import threading

from playwright.sync_api import Error, sync_playwright


CHROME = "/opt/fwrouter-test/chromium/chrome-linux64/chrome"
NAMES = ("plain.example.test", "hidden.example.test")


def _isolate() -> None:
    profile = json.loads(Path("/run/fwrouter-acceptance/profile.json").read_bytes())
    role = profile["network_testbed"]
    inode = str(Path("/proc/self/ns/net").stat().st_ino)
    host = role["host_netns_inode_sha256"]
    if (os.environ.get("FWROUTER_ENVIRONMENT") != "test" or not Path("/.dockerenv").is_file()
            or profile["profile"] != "hosted-kernel-packet" or role["role"] != "router"
            or host != profile["kernel_dataplane"]["host_netns_inode_sha256"]
            or len(host) != 64 or hashlib.sha256(inode.encode()).hexdigest() == host
            or profile["chromium"]["path"] != CHROME):
        raise RuntimeError
    # This child must never pass the packet harness's network capabilities to Chromium.
    header = (ctypes.c_uint32 * 2)(0x20080522, 0)
    empty = (ctypes.c_uint32 * 6)()
    if ctypes.CDLL(None).capset(ctypes.byref(header), ctypes.byref(empty)):
        raise RuntimeError
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    if int(status["NoNewPrivs"]) != 1 or any(int(status[k], 16) for k in ("CapEff", "CapPrm", "CapInh", "CapAmb")):
        raise RuntimeError


def _answer(query: bytes, config: bytes) -> tuple[bytes, tuple[str, int] | None]:
    if len(query) < 17 or query[4:6] != b"\x00\x01":
        raise ValueError
    labels = []
    pos = 12
    while query[pos]:
        length = query[pos]
        if length > 63 or pos + length > 266:
            raise ValueError
        labels.append(query[pos + 1:pos + 1 + length].decode("ascii").lower())
        pos += 1 + length
    qtype, qclass = struct.unpack_from("!HH", query, pos + 1)
    name = ".".join(labels)
    canonical = name.removeprefix("_8443._https.")
    valid = canonical in NAMES and qclass == 1
    data = b""
    if valid:
        if qtype == 1:
            data = bytes((10, 240, 0, 2))
        elif qtype == 65 and canonical == NAMES[1]:
            # HTTPS ServiceMode, same target, one ECHConfigList parameter.
            data = b"\x00\x01\x00" + struct.pack("!HH", 5, len(config)) + config
    header = query[:2] + struct.pack("!HHHHH", 0x8180 if valid else 0x8183, 1, int(bool(data)), 0, 0)
    answer = b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, 20, len(data)) + data if data else b""
    return header + query[12:pos + 5] + answer, (name, qtype) if valid else None


class _DoH(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        # A speculative browser socket cannot hold up the resolver accept loop.
        self.request.settimeout(4)
        self.request = self.server.context.wrap_socket(self.request, server_side=True)
        super().setup()

    def log_message(self, *args):
        pass

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/dns-query" or not 17 <= size <= 4096:
            self.send_error(400)
            return
        body, question = _answer(self.rfile.read(size), self.server.config)
        if question is not None:
            self.server.seen.add(question)
        # Chromium may start TLS as soon as the address is available. Order
        # only the hidden origin's parallel DoH answers, never the QUIC probe.
        if question == (NAMES[1], 1) and not self.server.https_sent.wait(timeout=2):
            self.server.order_timeout.set()
        self.send_response(200)
        self.send_header("Content-Type", "application/dns-message")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if question == (NAMES[1], 65):
            self.wfile.flush()
            self.server.https_sent.set()


def _resolver_identity(root: Path) -> tuple[ssl.SSLContext, str]:
    def openssl(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(["/usr/bin/openssl", *args], input=data, capture_output=True,
                              check=True, timeout=5, cwd=root).stdout

    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", "1", "-keyout", "key.pem", "-out", "cert.pem", "-subj",
            "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1")
    public = openssl("x509", "-in", "cert.pem", "-pubkey", "-noout")
    der = openssl("pkey", "-pubin", "-outform", "DER", data=public)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(root / "cert.pem", root / "key.pem")
    return ctx, base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")


def _probe(root: Path, endpoint: dict, server: http.server.ThreadingHTTPServer, pin: str) -> str:
    directory = root / "browser"
    directory.mkdir()
    template = f"https://127.0.0.1:{server.server_port}/dns-query"
    (directory / "Local State").write_text(json.dumps({
        "dns_over_https": {"mode": "secure", "templates": template},
    }))
    host = NAMES[int(endpoint["hidden"])]
    with sync_playwright() as pw:
        browser = pw.chromium.launch_persistent_context(
            str(directory), executable_path=CHROME, headless=True, timeout=8000,
            args=["--no-proxy-server", "--disable-background-networking", "--disable-dev-shm-usage",
                  "--enable-quic", "--quic-version=h3",
                  f"--origin-to-force-quic-on={host}:8443",
                  "--enable-features=EncryptedClientHello,UseDnsHttpsSvcbAlpn,AsyncDns",
                  f"--ignore-certificate-errors-spki-list={pin},{endpoint['pin']}"],
        )
        try:
            page = browser.new_page()
            session = browser.new_cdp_session(page)
            session.send("Network.enable")
            replies = {}

            def capture(event: dict) -> None:
                response = event["response"]
                if event["type"] == "Document":
                    replies[response["url"]] = response.get("securityDetails", {}).get("encryptedClientHello")

            session.on("Network.responseReceived", capture)
            url = f"https://{host}/secure"
            failures = []
            try:
                response = page.goto(url, wait_until="commit", timeout=8000)
            except Error as exc:
                reason = "tls"
                for code in ("NAME_NOT_RESOLVED", "DNS", "ADDRESS_UNREACHABLE", "CONNECTION", "EMPTY_RESPONSE",
                             "TIMED_OUT", "CERT", "SSL_PROTOCOL_ERROR", "SSL_VERSION", "SSL_BAD_RECORD",
                             "SSL", "ECH", "HTTP", "BLOCKED", "ABORTED", "NETWORK"):
                    if "ERR_" + code in str(exc):
                        reason = code.lower()
                        break
                if "Timeout" in str(exc):
                    reason = "timeout"
                if not endpoint["blocked"] or reason not in ("connection", "empty_response", "timed_out"):
                    failures.append(reason)
            else:
                if endpoint["blocked"]:
                    failures.append("unexpected")
                if not response or response.status != 200 or response.json() != {"origin": "owned-tls"}:
                    failures.append("response")
                # Drain earlier response events on this CDP session. Playwright
                # consumes the response body on a different protocol session.
                session.send("Network.disable")
                if type(replies.get(url)) is not bool:
                    failures.append("no_ech_evidence")
                elif replies[url] is not (host == NAMES[1]):
                    failures.append("negotiation")
            if (host, 1) not in server.seen:
                failures.append("no_a")
            if server.order_timeout.is_set():
                failures.append("https_order")
            if host == NAMES[1] and (host, 65) not in server.seen:
                failures.append("no_https")
            # Exercise the UDP path independently even if the TLS assertion failed.
            try:
                page.goto(f"https://{host}:8443/", wait_until="commit", timeout=2200)
            except Error:
                pass  # The sink never replies. The parent verifies delivery and attribution.
            else:
                failures.append("quic_response")
            return ",".join(failures) or "ok"
        finally:
            browser.close()


def main() -> str:
    stage = "profile"
    try:
        _isolate()
        endpoint = json.loads(sys.stdin.buffer.read(4096))
        config = base64.b64decode(endpoint["config"], validate=True)
        if len(base64.b64decode(endpoint["pin"], validate=True)) != 32 or not 16 < len(config) < 1024:
            return "certificate"
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            root = Path(temp)
            os.environ.update(HOME=temp, TMPDIR=temp)
            stage = "certificate"
            context, pin = _resolver_identity(root)
            stage = "resolver"
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DoH) as server:
                server.config = config
                server.seen = set()
                server.https_sent = threading.Event()
                server.order_timeout = threading.Event()
                server.context = context
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    stage = "launch"
                    return _probe(root, endpoint, server, pin)
                finally:
                    server.shutdown()
                    worker.join(timeout=2)
    except Exception:
        return stage


if __name__ == "__main__":
    print(main())
