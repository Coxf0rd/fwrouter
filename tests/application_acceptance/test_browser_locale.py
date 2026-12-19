from __future__ import annotations

import http.server
import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from contextlib import suppress
from pathlib import Path

import pytest
from .http_support import http_json


_BROWSER_DIAGNOSTIC_SCENARIOS = {
    "navigation": "browser_resource_diagnostic_navigation",
    "provider_exclusive": "browser_resource_diagnostic_provider_exclusive",
    "provider_error": "browser_resource_diagnostic_provider_error",
    "xray_client_editor": "browser_resource_diagnostic_xray_client_editor",
}
_CGROUP_V2_ROOT = Path("/sys/fs/cgroup")
_CGROUP_FILE_MAX_BYTES = 4096


def _read_cgroup_integer(cgroup_dir, filename):
    try:
        with (Path(cgroup_dir) / filename).open("rb") as source:
            raw = source.read(_CGROUP_FILE_MAX_BYTES + 1)
        if len(raw) > _CGROUP_FILE_MAX_BYTES:
            return None
        value = raw.decode("ascii").strip()
        if not value.isdecimal() or len(value) > 20:
            return None
        return int(value)
    except (OSError, UnicodeError, ValueError):
        return None


def _read_cgroup_events(cgroup_dir, filename, allowed_keys):
    result = {key: None for key in allowed_keys}
    try:
        with (Path(cgroup_dir) / filename).open("rb") as source:
            raw = source.read(_CGROUP_FILE_MAX_BYTES + 1)
        if len(raw) > _CGROUP_FILE_MAX_BYTES:
            return result
        lines = raw.decode("ascii").splitlines()
        for line in lines:
            parts = line.split()
            if len(parts) != 2 or parts[0] not in result or not parts[1].isdecimal():
                continue
            if len(parts[1]) <= 20:
                result[parts[0]] = int(parts[1])
    except (OSError, UnicodeError, ValueError):
        pass
    return result


def _filesystem_usage(statvfs_fn, path):
    try:
        stats = statvfs_fn(path)
        block_size = int(stats.f_frsize or stats.f_bsize)
        blocks = int(stats.f_blocks)
        free_blocks = int(stats.f_bfree)
        if block_size <= 0 or blocks < 0 or free_blocks < 0 or free_blocks > blocks:
            return {"used_bytes": None, "capacity_bytes": None}
        return {
            "used_bytes": (blocks - free_blocks) * block_size,
            "capacity_bytes": blocks * block_size,
        }
    except (OSError, AttributeError, TypeError, ValueError, OverflowError):
        return {"used_bytes": None, "capacity_bytes": None}


def _browser_resource_snapshot(cgroup_dir=_CGROUP_V2_ROOT, statvfs_fn=os.statvfs):
    """Return a fixed, bounded resource sample without process or environment details."""
    return {
        "memory_current_bytes": _read_cgroup_integer(cgroup_dir, "memory.current"),
        "memory_peak_bytes": _read_cgroup_integer(cgroup_dir, "memory.peak"),
        "memory_max_bytes": _read_cgroup_integer(cgroup_dir, "memory.max"),
        "memory_events": _read_cgroup_events(
            cgroup_dir, "memory.events", ("low", "high", "max", "oom", "oom_kill", "oom_group_kill"),
        ),
        "pids_current": _read_cgroup_integer(cgroup_dir, "pids.current"),
        "pids_max": _read_cgroup_integer(cgroup_dir, "pids.max"),
        "pids_events": _read_cgroup_events(cgroup_dir, "pids.events", ("max",)),
        "tmp": _filesystem_usage(statvfs_fn, "/tmp"),
        "dev_shm": _filesystem_usage(statvfs_fn, "/dev/shm"),
    }


def _safe_browser_resource_snapshot(snapshot_fn):
    try:
        return snapshot_fn()
    except Exception:
        return {
            "memory_current_bytes": None,
            "memory_peak_bytes": None,
            "memory_max_bytes": None,
            "memory_events": {key: None for key in ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")},
            "pids_current": None,
            "pids_max": None,
            "pids_events": {"max": None},
            "tmp": {"used_bytes": None, "capacity_bytes": None},
            "dev_shm": {"used_bytes": None, "capacity_bytes": None},
        }


def _launch_chromium_with_diagnostics(
    chromium, *, scenario, executable_path, args, request, record_property,
    snapshot_fn=_browser_resource_snapshot,
):
    property_name = _BROWSER_DIAGNOSTIC_SCENARIOS.get(scenario)
    if property_name is None:
        raise ValueError("unsupported browser diagnostic scenario")

    samples = [{"phase": "before_launch", "resources": _safe_browser_resource_snapshot(snapshot_fn)}]
    state = {"launch_outcome": "not_started"}

    def record_posttest_sample():
        samples.append({"phase": "posttest", "resources": _safe_browser_resource_snapshot(snapshot_fn)})
        try:
            encoded = json.dumps(
                {"schema": 1, "scenario": scenario, "launch_outcome": state["launch_outcome"],
                 "samples": samples},
                separators=(",", ":"),
            )
            if len(encoded) <= 4096:
                record_property(property_name, encoded)
        except Exception:
            # Diagnostics must never replace the browser/test result.
            return

    request.addfinalizer(record_posttest_sample)
    try:
        browser = chromium.launch(
            headless=True,
            executable_path=executable_path,
            args=args,
        )
    except BaseException:
        state["launch_outcome"] = "failed"
        samples.append({"phase": "after_launch", "resources": _safe_browser_resource_snapshot(snapshot_fn)})
        raise
    state["launch_outcome"] = "succeeded"
    samples.append({"phase": "after_launch", "resources": _safe_browser_resource_snapshot(snapshot_fn)})
    return browser


def _credential_rows_digest(rows: list[tuple[object, ...]]) -> str:
    """Compare credential state without exposing UUIDs, emails, or scopes in pytest output."""
    canonical = sorted(tuple(str(value) for value in row) for row in rows)
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()


def _subscription_credential_state(database: Path, scope: str) -> tuple[list[tuple], list[tuple]]:
    """Read target credentials and unrelated active credentials without app imports."""
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
    try:
        target = [tuple(row) for row in connection.execute(
            """SELECT scope, identity_id, client_uuid, client_email, epoch, revoked
               FROM subscription_node_credentials WHERE scope=? ORDER BY identity_id""",
            (scope,),
        )]
        unrelated_active = [tuple(row) for row in connection.execute(
            """SELECT scope, identity_id, client_uuid, client_email, epoch, revoked
               FROM subscription_node_credentials WHERE scope<>? AND revoked=0
               ORDER BY scope, identity_id""",
            (scope,),
        )]
        return target, unrelated_active
    finally:
        connection.close()


def _subscription_credential_history(database: Path, scope: str) -> list[tuple]:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=2)
    try:
        return [tuple(row) for row in connection.execute(
            """SELECT client_uuid, scope, identity_id, epoch, operation_id_sha256
               FROM subscription_node_credential_history WHERE scope=? ORDER BY identity_id""",
            (scope,),
        )]
    finally:
        connection.close()


def _matches_preferences_patch(response, browser_origin: str, server_id: str) -> bool:
    if response.request.method != "PATCH":
        return False
    expected_origin = urllib.parse.urlsplit(browser_origin)
    observed = urllib.parse.urlsplit(response.url)
    if (observed.scheme, observed.netloc) != (expected_origin.scheme, expected_origin.netloc):
        return False
    expected_parts = expected_origin.path.rstrip("/").split("/") + [
        "servers", str(server_id), "preferences",
    ]
    observed_parts = [urllib.parse.unquote(part) for part in observed.path.split("/")]
    return observed_parts == expected_parts


def _bounded_browser_api_response(response) -> dict[str, object]:
    summary: dict[str, object] = {
        "status": int(response.status),
        "status_text": str(response.status_text)[:160],
    }
    raw_length = response.headers.get("content-length", "")
    if not raw_length.isascii() or not raw_length.isdecimal() or int(raw_length) > 8192:
        summary["body_observation"] = "omitted_unbounded_length"
        return summary
    try:
        body = response.body()
        payload = json.loads(body) if len(body) == int(raw_length) else None
    except Exception:
        payload = None
        body = b""
    summary["body_bytes"] = min(len(body), 8192)
    if not isinstance(payload, dict):
        summary["json_object"] = False
        return summary
    summary["json_object"] = True
    if isinstance(payload.get("ok"), bool):
        summary["ok"] = payload["ok"]
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if (isinstance(code, str) and 0 < len(code) <= 80 and code.isascii()
                and all(char.isalnum() or char in "._-" for char in code)):
            summary["error_code"] = code
        summary["error_message_present"] = isinstance(error.get("message"), str)
    return summary


class _BridgeNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _UiAndApiBridge(http.server.SimpleHTTPRequestHandler):
    api_base = ""
    ui_root = Path("/workspace/ui")

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def translate_path(self, path: str) -> str:
        requested = Path(path.split("?", 1)[0].lstrip("/"))
        candidate = (self.ui_root / requested).resolve()
        if not candidate.is_relative_to(self.ui_root.resolve()):
            return str(self.ui_root / "index.html")
        return str(candidate)

    def do_GET(self):
        if self.path.startswith("/api/v2/"):
            self._proxy()
        else:
            super().do_GET()

    def do_POST(self):
        self._proxy()

    def do_PATCH(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()

    def _proxy(self):
        if not self.path.startswith("/api/v2/"):
            self.send_error(404)
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if content_length < 0 or content_length > 1024 * 1024:
            self.send_error(413)
            return
        body = self.rfile.read(content_length) if self.command in {"POST", "PUT", "PATCH", "DELETE"} else None
        # Forward only the explicit conditional presentation transport headers;
        # never derive authority from role or forwarding headers.
        forwarded = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        for name in ("Authorization", "Origin", "If-Match", "If-None-Match", "Host"):
            if self.headers.get(name) is not None:
                forwarded[name] = self.headers[name]
        request = urllib.request.Request(self.api_base + self.path, data=body, method=self.command,
                                         headers=forwarded)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _BridgeNoRedirect())
            with opener.open(request, timeout=8) as response:
                content = response.read(1024 * 1024 + 1)
                if len(content) > 1024 * 1024:
                    self.send_error(502)
                    return
                self.send_response(response.status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                if response.headers.get("ETag"):
                    self.send_header("ETag", response.headers["ETag"])
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                self.send_error(502, "Upstream redirect rejected")
                exc.close()
                return
            content = exc.read(1024 * 1024 + 1)
            if len(content) > 1024 * 1024:
                self.send_error(502)
                return
            self.send_response(exc.code)
            self.send_header("Content-Type", exc.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    def log_message(self, fmt, *args):
        return


@pytest.mark.browser
def test_real_chromium_navigation_locale_and_settings_write(acceptance_stack, request, record_property):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        pytest.fail(f"profile-pinned Playwright Python package is unavailable: {exc}")

    profile = acceptance_stack["profile"]
    api_origin = acceptance_stack["api"].removesuffix("/api/v2")
    parsed_api = urllib.parse.urlparse(api_origin)
    if parsed_api.scheme != "http" or parsed_api.hostname != "127.0.0.1" or not parsed_api.port or parsed_api.path:
        pytest.fail("browser bridge upstream must be a fixed loopback origin")
    server_type = type("BoundUiApiBridge", (_UiAndApiBridge,), {
        "api_base": api_origin,
        "ui_root": Path("/workspace/ui"),
    })
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server_type)
    server.daemon_threads = False
    server.block_on_close = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = _launch_chromium_with_diagnostics(
                playwright.chromium, scenario="navigation", executable_path=profile["chromium"]["path"],
                args=["--disable-dev-shm-usage", "--no-proxy-server"], request=request,
                record_property=record_property,
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            browser_origin = f"http://127.0.0.1:{server.server_port}"
            page.route("**/*", lambda route: route.continue_() if urllib.parse.urlparse(route.request.url).netloc == f"127.0.0.1:{server.server_port}" else route.abort())
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(browser_origin + "/", wait_until="domcontentloaded", timeout=15000)
            critical = page.evaluate("""async () => {
              const response = await fetch('/api/v2/ui/settings/workspace');
              return {status: response.status, body: await response.json()};
            }""")
            assert critical["status"] == 200 and critical["body"].get("ok") is True, critical
            error_code, error_body = http_json(acceptance_stack["api"] + "/__acceptance_missing_route__")
            assert error_code == 404 and isinstance(error_body, dict), {"status": error_code, "body": error_body}
            toggle = page.locator("#localeToggle")
            assert toggle.count() == 1
            current_locale = "ru"
            for width, height in ((1440, 900), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                for locale in ("ru", "en"):
                    if current_locale != locale:
                        toggle.click()
                        page.wait_for_function(f"document.documentElement.lang === '{locale}'", timeout=5000)
                        current_locale = locale
                    assert page.locator("html").get_attribute("lang") == locale
                    assert page.locator("[data-i18n='html.view.admin']").inner_text().strip() == ("Admin" if locale == "en" else "Админ")
                    for view in ("user", "admin", "settings"):
                        page.locator(f".seg__btn[data-view='{view}']").click()
                        assert page.locator("html").get_attribute("data-view") == view
                        overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth + 1")
                        assert overflow is False, {"viewport": width, "locale": locale, "view": view}
            if current_locale != "en":
                toggle.click()
                page.wait_for_function("document.documentElement.lang === 'en'", timeout=5000)

            page.locator(".seg__btn[data-view='settings']").click()
            page.locator("#settingsClientsTabConnections").click()
            toggle_system = page.locator("[data-settings-system-toggle]").first
            toggle_system.wait_for(state="visible", timeout=15000)
            system_id = str(toggle_system.get_attribute("data-settings-system-toggle") or "").strip()
            assert system_id
            before = page.evaluate("""async () => {
              const response = await fetch('/api/v2/ui/settings/display');
              return {status: response.status, body: await response.json()};
            }""")
            assert before["status"] == 200 and before["body"].get("ok") is True, before
            before_visibility = before["body"]["data"]["display_settings"]["system_visibility"][system_id]
            with page.expect_response(lambda response: response.url.endswith("/api/v2/ui/settings/display") and response.request.method == "PUT" and response.status == 200, timeout=10000):
                toggle_system.click()
            after = page.evaluate("""async () => {
              const response = await fetch('/api/v2/ui/settings/display');
              return {status: response.status, body: await response.json()};
            }""")
            assert after["status"] == 200 and after["body"].get("ok") is True, after
            after_visibility = after["body"]["data"]["display_settings"]["system_visibility"][system_id]
            assert after_visibility is (not before_visibility), {"before": before_visibility, "after": after_visibility}
            from fwrouter_api.services.ui_display_settings_store import _load_display_settings_raw
            stored = _load_display_settings_raw()
            assert stored.get("system_visibility", {}).get(system_id) is after_visibility

            rules_url = browser_origin + "/api/v2/rules/"
            writes = []

            def observe_rules_write(req):
                if req.url.startswith(rules_url) and req.method not in {"GET", "HEAD", "OPTIONS"}:
                    writes.append((req.method, urllib.parse.urlsplit(req.url).path))

            def draft_snapshot(response, *, present):
                assert response.status == 200
                payload = response.json()
                ok = payload["ok"]
                assert ok is True
                rules = payload["data"]["rules"]
                manual = rules["manual"]
                has_draft, text = manual["draft_present"], manual["draft_text"]
                assert has_draft is present
                assert text == ("" if present else None)
                version = manual["draft_version"]
                assert len(version) == 64 and all(c in "0123456789abcdef" for c in version)
                return version, manual["active_text"], rules["state"]["last_apply_job_id"]

            def reload_draft(*, present):
                page.locator("#rulesReload:enabled").wait_for(timeout=10000)
                with page.expect_response(
                    lambda r: r.url == rules_url + "summary" and r.request.method == "GET", timeout=10000,
                ) as read:
                    page.locator("#rulesReload").click()
                snapshot = draft_snapshot(read.value, present=present)
                page.locator("#rulesReload:enabled").wait_for(timeout=10000)
                assert page.locator("#rulesText").input_value() == ""
                assert page.locator("#rulesSave").is_enabled() is (not present)
                assert page.locator("#rulesRefresh").is_enabled() is present
                label = "The saved draft is empty." if present else "No saved draft."
                assert page.locator("#rulesDraftInfo").inner_text().startswith(label)
                return snapshot

            page.on("request", observe_rules_write)
            page.locator("#settingsSourceTabs [data-log-source=rules]").click()
            page.locator("details.settings-rules-editor > summary").click()
            # Finish the tab's automatic read before observing the explicit Reload.
            page.locator("#rulesSave:enabled").wait_for(timeout=10000)
            initial = reload_draft(present=False)
            with page.expect_response(
                lambda r: r.url == rules_url + "manual" and r.request.method == "POST", timeout=10000,
            ) as save:
                page.locator("#rulesSave").click()
            expected = {"text": "", "expected_draft_version": initial[0], "requested_by": "ui"}
            assert save.value.request.post_data_json == expected
            saved = draft_snapshot(save.value, present=True)
            assert saved[0] != initial[0] and saved[1:] == initial[1:]
            # Save performs its own readback. Apply is enabled only once that action settles.
            page.locator("#rulesRefresh:enabled").wait_for(timeout=10000)
            reloaded = reload_draft(present=True)
            assert reloaded == saved
            assert writes == [("POST", "/api/v2/rules/manual")]

            assert not page_errors, page_errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.browser
def test_real_chromium_provider_exclusive_control_persists_and_excludes_auto_candidate(
    acceptance_stack, request, record_property,
):
    from .test_core_provider_mihomo import _configure_provider, _enable_owned_mihomo_runtime_state, _seed_source
    from .joined_support import await_core_job

    stack = acceptance_stack
    api, bridge = stack["api"], stack["provider_bridge"]
    _enable_owned_mihomo_runtime_state()
    source_ref = _seed_source(stack)
    _configure_provider(api, source_ref)
    code, enable = http_json(f"{api}/subscription/sources/{source_ref}/provider", method="POST",
                             payload={"action": "enable"})
    assert code == 200 and enable.get("ok") is True, enable
    assert await_core_job(api, enable).get("status") == "success"
    from fwrouter_api.services.provider_managed import binding_for
    logical_id = binding_for(source_ref)["logical_server_id"]

    # A separate ordinary server keeps configured Auto membership outside the
    # exclusive source so the UI can prove configured and effective sets differ.
    code, ordinary = http_json(
        f"{api}/servers/custom/proxy", method="POST",
        payload={"server_name": "Acceptance ordinary proxy", "proxy_type": "socks5",
                 "host": "192.0.2.55", "port": 1080, "vpn_auto": False, "global_list": False},
    )
    assert code == 200 and ordinary.get("ok") is True, ordinary
    ordinary_server = ordinary.get("data", {}).get("custom_server", {}).get("server", {})
    ordinary_id = str(ordinary_server.get("server_id") or "")
    assert ordinary_id
    code, configured = http_json(
        f"{api}/servers/{ordinary_id}/preferences", method="PATCH",
        payload={"vpn_auto": True, "vpn_auto_priority": 1, "global_list": False,
                 "reconcile_mihomo": False, "requested_by": "acceptance-setup"},
    )
    assert code == 200 and configured.get("ok") is True, configured

    api_origin = api.removesuffix("/api/v2")
    server_type = type("BoundUiApiBridge", (_UiAndApiBridge,), {
        "api_base": api_origin,
        "ui_root": Path("/workspace/ui"),
    })
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server_type)
    server.daemon_threads = False
    server.block_on_close = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    browser = None
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = _launch_chromium_with_diagnostics(
                playwright.chromium, scenario="provider_exclusive",
                executable_path=stack["profile"]["chromium"]["path"],
                args=["--disable-dev-shm-usage", "--no-proxy-server"], request=request,
                record_property=record_property,
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            browser_origin = f"http://127.0.0.1:{server.server_port}"
            page.route("**/*", lambda route: route.continue_() if urllib.parse.urlparse(route.request.url).netloc == f"127.0.0.1:{server.server_port}" else route.abort())
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(browser_origin + "/", wait_until="domcontentloaded", timeout=15000)
            page.locator(".seg__btn[data-view='settings']").click()
            page.locator("#settingsSourceTabs [data-log-source='controls']").click()
            toggle = page.locator("[data-vpn-auto-exclusive]")
            toggle.wait_for(state="visible", timeout=15000)
            assert toggle.is_checked() is False
            encoded_source_ref = urllib.parse.quote(source_ref, safe="")
            with page.expect_response(lambda response: response.url.endswith(f"/subscription/sources/{encoded_source_ref}/vpn-auto-exclusive")
                                      and response.request.method == "POST", timeout=12000) as action:
                toggle.check()
            assert action.value.status == 200
            operation = action.value.json()
            completed = await_core_job(api, operation)
            assert completed.get("status") == "success", {"exclusive_job_status": completed.get("status")}
            page.wait_for_function("document.querySelector('[data-vpn-auto-exclusive]')?.checked === true", timeout=10000)

            code, subscription = http_json(f"{api}/subscription")
            assert code == 200 and subscription.get("ok") is True, subscription
            assert subscription["data"]["subscription"]["vpn_auto_exclusive"]["source_ref"] == source_ref
            code, servers = http_json(f"{api}/servers?inventory_state=active&limit=1000&include_provider_legacy=true")
            assert code == 200 and servers.get("ok") is True, servers
            server_rows = servers.get("data", {}).get("servers", [])
            provider_row = next((item for item in server_rows if item.get("server_id") == logical_id), None)
            ordinary_row = next((item for item in server_rows if item.get("server_id") == ordinary_id), None)
            assert provider_row is not None and ordinary_row is not None, {
                "logical_id": logical_id, "ordinary_id": ordinary_id,
                "server_ids": [item.get("server_id") for item in server_rows],
            }
            assert provider_row.get("vpn_auto_excluded") is False, provider_row
            assert provider_row.get("preferences", {}).get("vpn_auto") is True, provider_row
            assert provider_row.get("auto_eligible") is True, provider_row
            assert ordinary_row.get("vpn_auto_excluded") is True, ordinary_row
            assert ordinary_row.get("preferences", {}).get("vpn_auto") is True, ordinary_row
            assert ordinary_row.get("auto_eligible") is False, ordinary_row
            effective_before = sorted(item["server_id"] for item in server_rows if item.get("auto_eligible") is True)
            with urllib.request.urlopen("http://127.0.0.1:5200/proxies/vpn-auto", timeout=3) as response:
                runtime_before = json.loads(response.read(256 * 1024))
            runtime_targets_before = sorted(str(item) for item in runtime_before.get("all", []))

            # First Admin visit after Settings. Include background API GETs observed in this window.
            started = api_gets = None

            def count_get(req):
                nonlocal api_gets
                try:
                    if api_gets is not None and req.method == "GET" and req.url.startswith(browser_origin + "/api/v2/"):
                        api_gets += 1
                except Exception:
                    api_gets = None

            admin = page.locator(".seg__btn[data-view='admin']")
            with suppress(Exception):
                page.on("request", count_get)
                started = time.monotonic_ns()
                api_gets = 0
            try:
                admin.click()
                provider_candidate = page.locator(f'[data-auto-candidate="{logical_id}"]')
                ordinary_candidate = page.locator(f'[data-auto-candidate="{ordinary_id}"]')
                ordinary_candidate.wait_for(state="visible", timeout=15000)
            finally:
                observed, api_gets = api_gets, None
                finished = None
                with suppress(Exception):
                    finished = time.monotonic_ns()
                with suppress(Exception):
                    page.remove_listener("request", count_get)
            if started is not None and finished is not None and observed is not None:
                with suppress(Exception):
                    rows = page.locator("[data-auto-server-row]").count()
                    values = [(finished - started) // 1_000_000, observed, rows]
                    if all(type(n) is int and 0 <= n < 2**31 for n in values):
                        record_property("admin_autolist_v1", json.dumps(values, separators=(",", ":")))
            assert provider_candidate.is_checked(), logical_id
            assert ordinary_candidate.is_checked() and ordinary_candidate.is_enabled(), ordinary_id
            with page.expect_response(
                lambda response: _matches_preferences_patch(
                    response, browser_origin + "/api/v2", ordinary_id),
                timeout=12000,
            ) as save:
                # The checkbox is visually hidden beneath the styled track;
                # clicking the wrapping label is the actual user interaction.
                ordinary_candidate.locator("xpath=..").click()
            response_summary = _bounded_browser_api_response(save.value)
            assert response_summary["status"] == 200, response_summary
            code, after_servers = http_json(f"{api}/servers?inventory_state=active&limit=1000&include_provider_legacy=true")
            assert code == 200 and after_servers.get("ok") is True, after_servers
            after_rows = after_servers.get("data", {}).get("servers", [])
            provider_after = next(item for item in after_rows if item.get("server_id") == logical_id)
            ordinary_after = next(item for item in after_rows if item.get("server_id") == ordinary_id)
            assert provider_after.get("auto_eligible") is True, provider_after
            assert ordinary_after.get("preferences", {}).get("vpn_auto") is False, ordinary_after
            assert ordinary_after.get("vpn_auto_excluded") is True and ordinary_after.get("auto_eligible") is False, ordinary_after
            effective_after = sorted(item["server_id"] for item in after_rows if item.get("auto_eligible") is True)
            assert effective_after == effective_before, {"before": effective_before, "after": effective_after}
            with urllib.request.urlopen("http://127.0.0.1:5200/proxies/vpn-auto", timeout=3) as response:
                runtime_after = json.loads(response.read(256 * 1024))
            assert sorted(str(item) for item in runtime_after.get("all", [])) == runtime_targets_before
            from fwrouter_api.db.connection import db_session
            with db_session() as connection:
                persisted = connection.execute(
                    "SELECT vpn_auto FROM server_preferences WHERE server_id=?", (ordinary_id,)
                ).fetchone()
            assert persisted is not None and int(persisted["vpn_auto"]) == 0
            assert not errors, errors
            browser.close()
    finally:
        bridge.release_response()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.browser
def test_real_chromium_provider_controls_report_real_api_failure_without_success(
    acceptance_stack, request, record_property,
):
    from .test_core_provider_mihomo import _configure_provider, _seed_source

    stack = acceptance_stack
    source_ref = _seed_source(stack)
    _configure_provider(stack["api"], source_ref)
    stack["provider_bridge"].set_mode("slow_success")
    profile = stack["profile"]
    api_origin = stack["api"].removesuffix("/api/v2")
    server_type = type("BoundUiApiBridge", (_UiAndApiBridge,), {
        "api_base": api_origin,
        "ui_root": Path("/workspace/ui"),
    })
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server_type)
    server.daemon_threads = False
    server.block_on_close = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = _launch_chromium_with_diagnostics(
                playwright.chromium, scenario="provider_error", executable_path=profile["chromium"]["path"],
                args=["--disable-dev-shm-usage", "--no-proxy-server"], request=request,
                record_property=record_property,
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            browser_origin = f"http://127.0.0.1:{server.server_port}"
            page.route("**/*", lambda route: route.continue_() if urllib.parse.urlparse(route.request.url).netloc == f"127.0.0.1:{server.server_port}" else route.abort())
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(browser_origin + "/", wait_until="domcontentloaded", timeout=15000)
            page.locator(".seg__btn[data-view='settings']").click()
            page.locator("#settingsSourceTabs [data-log-source='controls']").click()
            root = page.locator("#providerManagedControls")
            root.wait_for(state="visible", timeout=15000)
            assert root.get_attribute("data-source-ref") == source_ref
            discover = root.locator('[data-provider-action="discover"]')
            with page.expect_response(lambda response: response.url.endswith("/provider/configs") and response.request.method == "POST", timeout=12000) as success_info:
                discover.click()
                assert stack["provider_bridge"].request_entered.wait(timeout=5), "provider call did not reach deterministic HTTP boundary"
                page.wait_for_function("document.querySelector('[data-provider-action=discover]')?.disabled === true", timeout=3000)
                assert root.get_attribute("data-action-state") == "RUNNING"
                stack["provider_bridge"].release_response()
            assert success_info.value.status == 200
            page.wait_for_function("document.querySelector('#providerManagedState')?.dataset.actionState === 'SUCCESS'", timeout=10000)

            stack["provider_bridge"].set_mode("429")
            discover = root.locator('[data-provider-action="discover"]')
            with page.expect_response(lambda response: response.url.endswith("/provider/configs") and response.request.method == "POST", timeout=12000) as response_info:
                discover.click()
            response = response_info.value
            assert response.status == 200
            page.wait_for_function("document.querySelector('#providerManagedState')?.classList.contains('is-error-scope')", timeout=5000)
            state = page.locator("#providerManagedState")
            assert state.inner_text().strip()
            assert state.get_attribute("data-action-state") == "FAILED"
            assert root.locator("[data-provider-action='discover']").is_visible()
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.browser
def test_real_chromium_xray_client_editor_uses_api_jobs_and_native_readback(
    acceptance_stack, request, record_property,
):
    stack = acceptance_stack
    api, profile = stack["api"], stack["profile"]
    from .joined_support import await_core_job
    from .test_core_provider_mihomo import (
        _configure_provider, _enable_owned_mihomo_runtime_state, _seed_source,
    )
    _enable_owned_mihomo_runtime_state()
    source_ref = _seed_source(stack)
    _configure_provider(api, source_ref)
    provider_code, provider_enable = http_json(
        f"{api}/subscription/sources/{source_ref}/provider", method="POST", payload={"action": "enable"},
    )
    assert provider_code == 200 and provider_enable.get("ok") is True, provider_enable
    provider_job = await_core_job(api, provider_enable)
    assert provider_job.get("status") == "success", provider_job

    code, accepted = http_json(
        f"{api}/xray/clients", method="POST",
        payload={"alias": "browser-client-before", "email": "browser-client", "requested_by": "hosted-browser",
                 "allow_blocked_egress": True},
    )
    assert code == 200 and accepted.get("ok") is True, accepted
    from .xray_support import assert_native_matches_active, await_job, loaded_identities
    creation = await_core_job(api, accepted)
    assert creation.get("status") == "success", creation
    result = creation.get("result") if isinstance(creation.get("result"), dict) else {}
    xray_result = result.get("xray_client") if isinstance(result.get("xray_client"), dict) else {}
    client = xray_result.get("client") if isinstance(xray_result.get("client"), dict) else {}
    client_id, email = str(client.get("client_id") or ""), str(client.get("email") or "")
    assert client_id and email == "browser-client"
    assert (client_id, email) in loaded_identities(stack["native"])

    def inventory_subscription_groups(expected_token: str) -> list[dict]:
        inventory_code, inventory = http_json(
            f"{api}/ui/settings/inventory?role=vless_client&limit=200&include_inactive=true&live_observations=true"
        )
        assert inventory_code == 200 and inventory.get("ok") is True, inventory
        data = inventory.get("data") if isinstance(inventory.get("data"), dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        return [item for item in items if isinstance(item, dict)
                and item.get("aggregate_kind") == "xray_subscription"
                and isinstance(item.get("subscription_client"), dict)
                and str(item["subscription_client"].get("token") or "").strip().lower()
                == expected_token.strip().lower()]

    def inventory_subscription_group(expected_token: str) -> dict:
        matches = inventory_subscription_groups(expected_token)
        assert len(matches) == 1, {"subscription_token": expected_token, "matches": matches}
        group = matches[0]
        subject_id = str(group.get("subject_id") or "")
        member_ids = group.get("subject_ids") if isinstance(group.get("subject_ids"), list) else []
        delete_ref = str(group.get("delete_ref") or "")
        subscription_client = group.get("subscription_client") if isinstance(group.get("subscription_client"), dict) else {}
        account_id = subscription_client.get("subscription_account_id")
        assert subject_id.startswith("xray-subscription:") and group.get("is_aggregate") is True, group
        assert member_ids and all(str(item).startswith("xray:") for item in member_ids), group
        assert type(account_id) is int and account_id > 0, group
        assert delete_ref == f"subscription-account:{account_id}", group
        return group

    def native_member_ids(group: dict) -> set[str]:
        return {str(item)[len("xray:"):] for item in group["subject_ids"]}

    original_group = inventory_subscription_group(email)
    original_subject_id = str(original_group["subject_id"])
    original_group_member_ids = native_member_ids(original_group)
    initial_native_ids = {identity for identity, _identity_email in loaded_identities(stack["native"])}
    assert original_group_member_ids <= initial_native_ids, {
        "missing_original_profile_members": len(original_group_member_ids - initial_native_ids),
    }
    active_config = stack["state"] / "xray" / "config.json"

    api_origin = api.removesuffix("/api/v2")
    server_type = type("BoundUiApiBridge", (_UiAndApiBridge,), {
        "api_base": api_origin,
        "ui_root": Path("/workspace/ui"),
    })
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server_type)
    server.daemon_threads = False
    server.block_on_close = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    browser = None
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = _launch_chromium_with_diagnostics(
                playwright.chromium, scenario="xray_client_editor", executable_path=profile["chromium"]["path"],
                args=["--disable-dev-shm-usage", "--no-proxy-server"], request=request,
                record_property=record_property,
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            browser_origin = f"http://127.0.0.1:{server.server_port}"
            page.route("**/*", lambda route: route.continue_() if urllib.parse.urlparse(route.request.url).netloc == f"127.0.0.1:{server.server_port}" else route.abort())
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(browser_origin + "/", wait_until="domcontentloaded", timeout=15000)
            page.locator(".seg__btn[data-view='settings']").click()
            page.locator("#settingsClientsTabVless").click()
            create_requests: list[str] = []
            page.on("request", lambda request: create_requests.append(request.url)
                    if request.method == "POST" and request.url.endswith("/api/v2/xray/clients") else None)
            page.locator("#settingsExternalClientCreateHeader").click()
            page.locator("#settingsExternalClientCreateSubmit").click()
            assert page.locator("#settingsExternalClientCreateState").inner_text().strip()
            assert not create_requests, "invalid UI form must be rejected before issuing an API mutation"
            page.locator("#settingsExternalClientAlias").fill("browser-ui-create-denied")
            page.locator("#settingsExternalClientEmail").fill("browser-ui-create-denied")
            before_failed_create = active_config.read_bytes()
            before_failed_loaded = loaded_identities(stack["native"])
            before_failed_commands = len(stack["native"].diagnostic_snapshot()["commands"])
            stack["native"].corrupt_next_candidate()
            with page.expect_response(lambda response: response.url.endswith("/api/v2/xray/clients")
                                      and response.request.method == "POST", timeout=12000) as create_response:
                page.locator("#settingsExternalClientCreateSubmit").click()
            create_body = create_response.value.json()
            assert create_response.value.status == 200, create_body
            failed_create = await_job(api, create_body)
            assert failed_create.get("status") == "failed", failed_create
            failure_result = failed_create.get("result") if isinstance(failed_create.get("result"), dict) else {}
            failure_client = failure_result.get("xray_client") if isinstance(failure_result.get("xray_client"), dict) else {}
            assert failure_client.get("ok") is False, failed_create
            page.wait_for_function(
                "document.querySelector('#settingsExternalClientCreateState')?.dataset.actionState === 'FAILED'",
                timeout=15000,
            )
            assert "browser-ui-create-denied" not in page.locator("#settingsClientsWrap").inner_text()
            assert page.locator("#settingsExternalClientCreateState").inner_text().strip()
            row = page.locator(f'[data-settings-client-row="{original_subject_id}"]')
            row.wait_for(state="visible", timeout=15000)
            assert active_config.read_bytes() == before_failed_create
            assert loaded_identities(stack["native"]) == before_failed_loaded
            assert all(identity_email != "browser-ui-create-denied"
                       for _identity, identity_email in loaded_identities(stack["native"]))
            assert inventory_subscription_groups("browser-ui-create-denied") == []
            group_after_failed_create = inventory_subscription_group(email)
            assert group_after_failed_create["subject_id"] == original_group["subject_id"]
            assert group_after_failed_create["subject_ids"] == original_group["subject_ids"]
            assert group_after_failed_create["delete_ref"] == original_group["delete_ref"]
            failed_native_commands = stack["native"].diagnostic_snapshot()["commands"][before_failed_commands:]
            assert any(
                command.get("service") == "xray"
                and "-test" in command.get("argument_flags", [])
                and isinstance(command.get("exit_code"), int)
                and command.get("exit_code") != 0
                for command in failed_native_commands
            ), failed_native_commands
            assert_native_matches_active(stack["native"], active_config)

            before_retry_commands = len(stack["native"].diagnostic_snapshot()["commands"])
            with page.expect_response(lambda response: response.url.endswith("/api/v2/xray/clients")
                                      and response.request.method == "POST", timeout=12000) as retry_response:
                page.locator("#settingsExternalClientCreateSubmit").click()
            retry_body = retry_response.value.json()
            assert retry_response.value.status == 200, retry_body
            successful_retry = await_job(api, retry_body)
            assert successful_retry.get("status") == "success", successful_retry
            retry_result = successful_retry.get("result") if isinstance(successful_retry.get("result"), dict) else {}
            retry_xray_result = retry_result.get("xray_client") if isinstance(retry_result.get("xray_client"), dict) else {}
            retry_client = retry_xray_result.get("client") if isinstance(retry_xray_result.get("client"), dict) else {}
            retry_client_id = str(retry_client.get("client_id") or "")
            retry_email = str(retry_client.get("email") or "")
            assert retry_client_id and retry_email == "browser-ui-create-denied", successful_retry
            retry_group = inventory_subscription_group(retry_email)
            retry_subject_id = str(retry_group["subject_id"])
            retry_group_member_ids = native_member_ids(retry_group)
            assert retry_subject_id != original_subject_id
            assert retry_group["subject_ids"]
            successful_native_commands = stack["native"].diagnostic_snapshot()["commands"][before_retry_commands:]
            assert any(
                command.get("service") == "xray"
                and "-test" in command.get("argument_flags", [])
                and command.get("exit_code") == 0
                for command in successful_native_commands
            ), successful_native_commands
            retry_row = page.locator(f'[data-settings-client-row="{retry_subject_id}"]')
            retry_row.wait_for(state="visible", timeout=15000)
            loaded_after_retry = set(loaded_identities(stack["native"]))
            loaded_ids_after_retry = {identity for identity, _identity_email in loaded_after_retry}
            assert (retry_client_id, retry_email) in loaded_after_retry
            assert retry_group_member_ids <= loaded_ids_after_retry, {
                "missing_retry_profile_members": len(retry_group_member_ids - loaded_ids_after_retry),
            }
            assert original_group_member_ids <= loaded_ids_after_retry, {
                "missing_original_profile_members_after_retry": len(original_group_member_ids - loaded_ids_after_retry),
            }
            assert_native_matches_active(stack["native"], active_config)

            loaded_before_alias = set(loaded_identities(stack["native"]))
            alias = row.locator("[data-settings-alias-for]")
            alias.fill("browser-client-edited")
            encoded_subject_id = urllib.parse.quote(original_subject_id, safe="")
            with page.expect_response(lambda response: response.url.endswith(f"/subjects/{encoded_subject_id}/alias") and response.request.method == "PATCH", timeout=12000) as patch_response:
                row.locator(f'[data-settings-save-item="{original_subject_id}"]').click()
            assert patch_response.value.status == 200
            assert patch_response.value.json().get("ok") is True, patch_response.value.json()
            page.wait_for_function(
                "([id, value]) => document.querySelector(`[data-settings-client-row=\"${CSS.escape(id)}\"] [data-settings-alias-for]`)?.value === value",
                arg=[original_subject_id, "browser-client-edited"], timeout=15000,
            )
            assert set(loaded_identities(stack["native"])) == loaded_before_alias

            loaded_before_delete = set(loaded_identities(stack["native"]))
            loaded_ids_before_delete = {identity for identity, _identity_email in loaded_before_delete}
            assert original_group_member_ids <= loaded_ids_before_delete, {
                "missing_original_profile_members_before_delete": len(original_group_member_ids - loaded_ids_before_delete),
            }
            subscription_token = str(
                (original_group.get("subscription_client") or {}).get("token") or ""
            )
            assert subscription_token, "generated subscription fixture has no stable account token"
            credential_scope = f"subscription:{subscription_token}"
            database = stack["state"] / "fwrouter.db"
            credentials_before_delete, unrelated_active_before_delete = _subscription_credential_state(
                database, credential_scope,
            )
            assert credentials_before_delete and all(row[5] == 0 for row in credentials_before_delete), (
                "actual generated subscription fixture must have active durable credentials; "
                f"observed_rows={len(credentials_before_delete)}"
            )
            history_before_delete = _subscription_credential_history(database, credential_scope)
            encoded_delete_ref = urllib.parse.quote(str(original_group["delete_ref"]), safe="")
            delete = row.locator('[data-settings-delete-kind="xray_client_group"]')
            assert delete.get_attribute("data-settings-delete-id") == original_subject_id
            with page.expect_response(lambda response: response.url.endswith(f"/xray/subscription-profiles/{encoded_delete_ref}") and response.request.method == "DELETE", timeout=12000) as delete_response:
                delete.click()
            delete_body = delete_response.value.json()
            assert delete_response.value.status == 200 and delete_body.get("ok") is True, delete_body
            deleted_profile = await_job(api, delete_body)
            assert deleted_profile.get("status") == "success", deleted_profile
            page.wait_for_selector(f'[data-settings-client-row="{original_subject_id}"]', state="detached", timeout=15000)
            loaded_after_delete = set(loaded_identities(stack["native"]))
            assert not any(identity in original_group_member_ids for identity, _email in loaded_after_delete), {
                "group_members_remaining": len(original_group_member_ids.intersection(identity for identity, _email in loaded_after_delete)),
            }
            assert (client_id, email) not in loaded_after_delete
            credentials_after_delete, unrelated_active_after_delete = _subscription_credential_state(
                database, credential_scope,
            )
            expected_revoked_credentials = sorted(
                (row[0], row[1], row[2], row[3], row[4] + 1, 1)
                for row in credentials_before_delete
            )
            assert _credential_rows_digest(credentials_after_delete) == _credential_rows_digest(
                expected_revoked_credentials
            ), (
                "account deletion must atomically tombstone the exact durable credential set; "
                f"before={len(credentials_before_delete)} after={len(credentials_after_delete)}"
            )
            expected_new_history = [
                (
                    row[2], row[0], row[1], row[4],
                    hashlib.sha256(f"revoke:{row[0]}:{row[1]}:{row[4]}".encode()).hexdigest(),
                )
                for row in credentials_before_delete
            ]
            history_after_delete = _subscription_credential_history(database, credential_scope)
            assert _credential_rows_digest(history_after_delete) == _credential_rows_digest(
                history_before_delete + expected_new_history
            ), (
                "account deletion must retain one exact history record per retired credential; "
                f"before={len(history_before_delete)} after={len(history_after_delete)}"
            )
            assert _credential_rows_digest(unrelated_active_after_delete) == _credential_rows_digest(
                unrelated_active_before_delete
            ), (
                "account deletion must preserve unrelated active credentials; "
                f"before={len(unrelated_active_before_delete)} after={len(unrelated_active_after_delete)}"
            )
            assert not page_errors, page_errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.browser
def test_real_chromium_client_list_unlock_conditional_edit_and_conflict(acceptance_stack):
    """Real browser→owned TLS bridge→API; not deployed TLS/custody proof."""
    import secrets
    import ssl
    import subprocess
    from playwright.sync_api import sync_playwright
    from .test_database_application import _presentation_http, _presentation_policy

    stack = acceptance_stack
    token = secrets.token_hex(32)
    server_type = type("PresentationUiApiBridge", (_UiAndApiBridge,), {
        "api_base": stack["api"].removesuffix("/api/v2"), "ui_root": Path("/workspace/ui"),
    })
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server_type)
    server.daemon_threads = False
    server.block_on_close = True
    origin = f"https://127.0.0.1:{server.server_port}"
    cert = stack["state"] / "browser-test-cert.pem"
    key = stack["state"] / "browser-test-key.pem"
    try:
        subprocess.run(
            ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(key), "-out", str(cert), "-days", "1",
             "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, capture_output=True, timeout=10,
        )
        key.chmod(0o600)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        _presentation_policy(stack, token, origin=origin)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=stack["profile"]["chromium"]["path"],
                    args=["--disable-dev-shm-usage", "--no-sandbox"], headless=True,
                )
                try:
                    # Self-signed certificate belongs only to this fixture. This
                    # explicit exception is not production certificate validation.
                    page = browser.new_page(ignore_https_errors=True)
                    page.goto(origin + "/", wait_until="domcontentloaded", timeout=20000)
                    page.locator(".seg__btn[data-view='settings']").click()
                    flag = page.locator("#settingsClientListShowInactive")
                    flag.wait_for(state="visible", timeout=15000)
                    page.wait_for_function("document.querySelector('#settingsClientListCurrent').textContent.length > 0")
                    assert flag.is_disabled()
                    page.locator("#settingsClientListCapability").fill(token)
                    page.locator("#settingsClientListUnlock").click()
                    page.wait_for_function("!document.querySelector('#settingsClientListShowInactive').disabled")
                    assert page.locator("#settingsClientListCapability").input_value() == ""
                    initial = flag.is_checked()
                    flag.set_checked(not initial)
                    with page.expect_response(lambda r: r.url.endswith("/api/v2/ui/settings/client-list") and r.request.method == "PATCH" and r.status == 200):
                        page.locator("#settingsClientListSave").click()
                    code, observed = _presentation_http(stack)
                    assert code == 200
                    current = observed["data"]["client_list"]
                    assert current["show_inactive"] is not initial
                    # Another real API client performs A→B→A. The old UI token
                    # must conflict even though the displayed value is unchanged.
                    for value in (initial, not initial):
                        code, changed = _presentation_http(stack, method="PATCH", token=token,
                                                           etag=current["etag"], value=value)
                        assert code == 200
                        current = changed["data"]["client_list"]
                    flag.set_checked(initial)
                    with page.expect_response(lambda r: r.url.endswith("/api/v2/ui/settings/client-list") and r.request.method == "PATCH" and r.status == 412):
                        page.locator("#settingsClientListSave").click()
                    page.wait_for_function("document.querySelector('#settingsClientListStatus').dataset.state === 'conflict'")
                    assert flag.is_checked() is initial
                    code, after_conflict = _presentation_http(stack)
                    assert code == 200 and after_conflict["data"]["client_list"]["show_inactive"] is not initial
                    assert page.evaluate("token => !JSON.stringify([Object.assign({}, localStorage), Object.assign({}, sessionStorage)]).includes(token)", token)
                    credential_leaked = token in page.url
                    assert credential_leaked is False
                    _presentation_policy(stack, secrets.token_hex(32), origin=origin)
                    with page.expect_response(lambda r: r.url.endswith("/api/v2/ui/settings/client-list") and r.request.method == "PATCH" and r.status in (401, 403)):
                        page.locator("#settingsClientListSave").click()
                    page.wait_for_function("document.querySelector('#settingsClientListSetting').dataset.authorization === 'locked'")
                    assert flag.is_checked() is initial
                    assert flag.is_disabled()
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    finally:
        server.server_close()
        cert.unlink(missing_ok=True)
        key.unlink(missing_ok=True)


def test_presentation_bridge_rejects_redirect_and_environment_proxy(acceptance_stack, monkeypatch):
    """Actual owned listeners; redirect/proxy sink must receive no request."""
    import secrets

    hits = []
    token = secrets.token_hex(32)

    class Sink(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(True)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    sink = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sink)

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{sink.server_port}/credential-sink")
            self.end_headers()

        def log_message(self, *_args):
            pass

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    bridge_type = type("NoRedirectPresentationBridge", (_UiAndApiBridge,), {
        "api_base": f"http://127.0.0.1:{upstream.server_port}",
        "ui_root": acceptance_stack["state"],
    })
    bridge = http.server.ThreadingHTTPServer(("127.0.0.1", 0), bridge_type)
    servers = (sink, upstream, bridge)
    threads = []
    try:
        for server in servers:
            server.daemon_threads = False
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
            thread.start()
            threads.append(thread)
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{sink.server_port}")
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{sink.server_port}")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.setenv("NO_PROXY", "")
        request = urllib.request.Request(
            f"http://127.0.0.1:{bridge.server_port}/api/v2/ui/settings/client-list",
            headers={"Authorization": "Bearer " + token, "Origin": "https://presentation.test"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _BridgeNoRedirect())
        try:
            response = opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            assert response.code == 502
            response.read(8192)
        assert hits == [], "redirect or environment proxy received an unauthorized request"
    finally:
        for server in reversed(servers[:len(threads)]):
            server.shutdown()
        for server in servers:
            server.server_close()
        for thread in threads:
            thread.join(timeout=3)
            assert not thread.is_alive(), "owned redirect/proxy fixture thread survived cleanup"
