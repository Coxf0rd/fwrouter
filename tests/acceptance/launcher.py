#!/usr/bin/env python3
"""Fail-closed hosted acceptance launcher; ordinary use is source-only prepare."""
from __future__ import annotations

import argparse
import ast
from functools import lru_cache
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tarfile
import uuid
import socket
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
OWNER_LABEL = "io.fwrouter.acceptance.owner"
RUN_LABEL = "io.fwrouter.acceptance.run"
OWNER_VALUE = "fwrouter-test-harness-v1"
PROFILE_SCHEMA = "fwrouter-acceptance-profile/v2"
DEPENDENCY_CONSUMER_LOCK_PATH = ROOT / "tests/acceptance/dependency-image-consumer.lock.json"
DEPENDENCY_LOCK_PATH = ROOT / "tests/acceptance/dependency-image.lock.json"
DEPENDENCY_APPLICATION_DOCKERFILE = "tests/acceptance/Application.Dependencies.Dockerfile"
LEGACY_APPLICATION_DOCKERFILE = "tests/acceptance/Dockerfile"
DOCKER_ROOT_MAX_DEPENDENCY_IMAGE_BYTES = 4 * 1024 ** 3
DOCKER_ROOT_COLD_PULL_MIN_FREE_BYTES = 5 * 1024 ** 3
DOCKER_ROOT_WARM_BUILD_MIN_FREE_BYTES = 1024 ** 3
DOCKER_ROOT_AFTER_BUILD_MIN_FREE_BYTES = 512 * 1024 ** 2
DOCKER_ROOT_AFTER_RUN_MIN_FREE_BYTES = 512 * 1024 ** 2
DOCKER_ROOT_AFTER_CLEANUP_MIN_FREE_BYTES = 256 * 1024 ** 2
KERNEL_PACKET_TOOL_PACKAGE_VERSIONS = {
    "nftables": "1.0.6-2+deb12u2", "iproute2": "6.1.0-3", "tcpdump": "4.99.3-1",
    "libpcap0.8": "1.10.3-1", "dnsmasq-base": "2.93-0+fwrouter1~deb12u1", "iptables": "1.8.9-2",
    "bind9-dnsutils": "1:9.18.49-1~deb12u1",
}
MAX_RECEIPT_BYTES = 2 * 1024 * 1024
MAX_TEST_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_TEST_SECONDS = 900
APPLICATION_MEMORY_LIMIT_BYTES = 2560 * 1024 ** 2
ALLOWED_PREFIXES = (
    "backend/fwrouter_api/", "backend/tests/", "backend/pyproject.toml", "ui/",
    "tests/application_acceptance/", "tests/acceptance/",
    "tests/gates/requirements-ci.txt", "host/libexec/fwrouter/traffic-collect.sh",
)
KERNEL_SCRIPT_SOURCES = (
    "host/libexec/fwrouter/dataplane-common.sh",
    "host/libexec/fwrouter/dataplane-check.sh",
    "host/libexec/fwrouter/dataplane-apply.sh",
    "host/libexec/fwrouter/dataplane-rollback.sh",
    "host/libexec/fwrouter/dataplane-snapshot-state.py",
)
KERNEL_SCRIPT_TARGETS = {
    "host/libexec/fwrouter/dataplane-common.sh": "/usr/local/libexec/fwrouter/dataplane-common.sh",
    "host/libexec/fwrouter/dataplane-check.sh": "/usr/local/libexec/fwrouter/dataplane-check.sh",
    "host/libexec/fwrouter/dataplane-apply.sh": "/usr/local/libexec/fwrouter/dataplane-apply.sh",
    "host/libexec/fwrouter/dataplane-rollback.sh": "/usr/local/libexec/fwrouter/dataplane-rollback.sh",
    "host/libexec/fwrouter/dataplane-snapshot-state.py": "/usr/local/libexec/fwrouter/dataplane-snapshot-state.py",
}
KERNEL_DEBIAN_SNAPSHOT = "https://snapshot.debian.org/archive/debian/20261009T000000Z"
FORBIDDEN_PARTS = {
    ".venv", "__pycache__", "node_modules", ".git", "secrets",
    "credentials", "private", "certificates",
}
FORBIDDEN_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".wal", ".shm", ".log", ".bak", ".backup",
                      ".tar", ".gz", ".zip", ".pem", ".key", ".p12", ".pfx")
PRODUCTION_MARKERS = (
    Path("/opt/fwrouter-api"), Path("/opt/fwrouter-xray"),
    Path("/opt/fwrouter-mihomo"), Path("/var/lib/fwrouter-v2"),
    Path("/run/fwrouter-v2"), Path("/etc/systemd/system/fwrouter-api.service"),
    Path("/etc/fwrouter"), Path("/opt/fw-metrics"), Path("/var/lib/fw-metrics"),
)
BASE_IMAGE_RE = re.compile(r"^[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_SECRET = re.compile(
    r"(?i)([\"']?\b(?:password|passwd|secret|token|authorization|api[_-]?key|private[_-]?key|"
    r"pre[_-]?shared[_-]?key|client[_-]?secret|credential)\b[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_PUBLIC_BEARER = re.compile(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+")
_PUBLIC_PEM = re.compile(r"-----BEGIN [^-]+-----.*?-----END [^-]+-----", re.DOTALL)
_PUBLIC_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\b")
_PUBLIC_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_DIAGNOSTIC_NODEIDS = {
    "xray-diagnostic": "tests/application_acceptance/test_xray_api.py::test_api_xray_client_create_delete_has_native_loaded_readback",
    "provider-diagnostic": "tests/application_acceptance/test_core_provider_mihomo.py::test_core_subscription_provider_discovery_exclusive_intent_and_real_mihomo_child",
    "browser-diagnostic": "tests/application_acceptance/test_browser_locale.py::test_real_chromium_xray_client_editor_uses_api_jobs_and_native_readback",
}
_PROVIDER_COHORT_NODEIDS = (
    "tests/application_acceptance/test_browser_locale.py::test_real_chromium_provider_exclusive_control_persists_and_excludes_auto_candidate",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_core_subscription_provider_discovery_exclusive_intent_and_real_mihomo_child",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_provider_failure_applies_emergency_direct_and_failed_reentry_stays_direct",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_handoff_rejects_stale_selection_after_real_selector_wins_probe_race",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_rejects_old_probe_after_real_mihomo_incarnation_change",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_fences_concurrent_public_exclusive_intent_change",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-timeout]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-rate-limited]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-malformed]",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_status_controls_real_core_apply_and_native_mihomo_parity[unknown-status-neutral]",
    "tests/application_acceptance/test_xray_generation.py::test_xray_generation_fence_rejects_replaced_native_incarnation",
    "tests/application_acceptance/test_xray_generation.py::test_unverified_subscription_inventory_stays_pending_across_startup_until_native_retry",
)
_FENCE_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-unavailable]",
    "tests/application_acceptance/test_xray_generation.py::test_real_core_selection_cas_miss_reconciles_after_native_readback_without_provider_retry",
)
_RECOVERY_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_provider_failure_applies_emergency_direct_and_failed_reentry_stays_direct",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_handoff_rejects_stale_selection_after_real_selector_wins_probe_race",
)
_REENTRY_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_rejects_old_probe_after_real_mihomo_incarnation_change",
    "tests/application_acceptance/test_core_provider_mihomo.py::test_provider_reentry_fences_concurrent_public_exclusive_intent_change",
)
_TARGET_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_core_provider_mihomo.py::test_confirmed_recovery_typed_provider_api_errors_are_unknown_not_member_down[recovery-unavailable]",
    "tests/application_acceptance/test_xray_generation.py::test_real_core_selection_cas_miss_reconciles_after_native_readback_without_provider_retry",
    "tests/application_acceptance/test_browser_locale.py::test_real_chromium_xray_client_editor_uses_api_jobs_and_native_readback",
)
_KERNEL_RECOVERY_SUITE = "kernel-recovery-diagnostic"
_KERNEL_DATAPLANE_SUITES = {
    _KERNEL_RECOVERY_SUITE, "provider-cohort", "reentry-diagnostic",
    "final-regressions-diagnostic",
}
_PACKET_DIAGNOSTIC_SUITE = "packet-diagnostic"
_RUNTIME_SCALE_DIAGNOSTIC_SUITE = "runtime-scale-diagnostic"
_IDENTITY_DIAGNOSTIC_SUITE = "identity-diagnostic"
_PACKET_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_packet_dataplane.py::test_core_vpn_emergency_direct_reentry_forwards_owned_tcp_udp_dns_without_leaks",
    "tests/application_acceptance/test_packet_dataplane.py::test_verified_legacy_admission_survives_normal_startup_without_reapply_or_refresh",
    "tests/application_acceptance/test_packet_dataplane.py::test_fixed_legacy_admission_survives_two_normal_startups",
    "tests/application_acceptance/test_runtime_scale.py::test_large_mihomo_health_readback_stays_bounded_under_concurrent_api_load",
)
_RUNTIME_SCALE_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_runtime_scale.py::test_large_mihomo_health_readback_stays_bounded_under_concurrent_api_load",
)
_IDENTITY_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_xray_generation.py::test_xray_reviewed_identity_migration_preserves_credentials_through_refresh_restart_recovery",
)
_FINAL_REGRESSIONS_DIAGNOSTIC_SUITE = "final-regressions-diagnostic"
_FINAL_REGRESSIONS_DIAGNOSTIC_NODEIDS = (
    "tests/application_acceptance/test_database_application.py::test_current_schema_initialization_preserves_control_plane_and_native_state",
    *_RECOVERY_DIAGNOSTIC_NODEIDS,
    "tests/application_acceptance/test_browser_locale.py::test_real_chromium_xray_client_editor_uses_api_jobs_and_native_readback",
)
_DIAGNOSTIC_SUITES = {*_DIAGNOSTIC_NODEIDS, "provider-cohort", "fence-diagnostic", "target-diagnostic",
                      "recovery-diagnostic", "reentry-diagnostic", _KERNEL_RECOVERY_SUITE,
                      _PACKET_DIAGNOSTIC_SUITE, _RUNTIME_SCALE_DIAGNOSTIC_SUITE,
                      _IDENTITY_DIAGNOSTIC_SUITE, _FINAL_REGRESSIONS_DIAGNOSTIC_SUITE}
_KERNEL_SUITES = {"kernel-preflight"}
PACKET_NETWORKS = {
    "lan": {"subnet": "10.240.0.0/29", "gateway": "10.240.0.6", "router": "10.240.0.1", "client": "10.240.0.2"},
    "wan": {"subnet": "198.18.240.0/29", "gateway": "198.18.240.6", "router": "198.18.240.1", "endpoint": "198.18.240.2"},
}
GENERAL_NETWORK = {
    "subnet": "172.18.0.0/24", "gateway": "172.18.0.254", "address": "172.18.0.1",
}
PACKET_ROLE_DIAGNOSTIC_ROOT = "/tmp/fwrouter-packet-diagnostics"
PACKET_ROLE_DIAGNOSTIC_LIMIT = 4096
STARTUP_DIAGNOSTIC_INPUT_LIMIT = 512 * 1024
STARTUP_DIAGNOSTIC_OUTPUT_LIMIT = 16 * 1024
_STARTUP_DIAGNOSTIC_FAILURES = {
    "invalid_readiness_timing", "readiness_deadline_exceeded", "startup_recovery_failed",
    "startup_recovery_not_completed", "worker_exited_before_readiness",
}
_STARTUP_DIAGNOSTIC_QUALIFICATIONS = {
    "qualified_startup_recovery", "qualified_startup_tasks",
}
_STARTUP_DIAGNOSTIC_PHASES = {
    "_prospective_profile_bindings", "_stage_profile_native_candidates",
    "_apply_staged_mihomo_candidate", "_write_xray_generation_checkpoint",
    "_restore_xray_generation_checkpoint", "_finalize_xray_profile_publication",
    "_publish_mihomo_udp_receipt_with_owner", "subject_policy.default_enforcement",
    "mihomo_config.write_candidate", "mihomo_config.validate_candidate",
    "subscription_pipeline.validate_candidate", "recover_startup_live_routing_from_persisted_mode",
    "recover_startup_mihomo_selector", "recover_startup_intended_routing",
    "recover_startup_scoped_subject_routing", "recover_startup_xray_subscription_profiles",
    "_run_startup_dnsmasq_reconcile_step", "startup.read_dataplane_payload",
    "startup.wait_vpn_dataplane_ready", "startup.apply_global_mode_immediately",
    "startup.promote_mihomo_candidate_config", "startup.dataplane.read_effective_rules_artifact",
    "startup.dataplane.build_nft_rule_sets", "startup.dataplane_status.build_applied_runtime_enforcement",
    "startup.apply.build_global_preflight", "startup.apply.build_applied_runtime_enforcement",
    "startup.mihomo.config_runtime_details", "startup.mihomo.config_text",
}
_STARTUP_DIAGNOSTIC_NODEID = (
    "tests/application_acceptance/test_runtime_scale.py::"
    "test_large_mihomo_health_readback_stays_bounded_under_concurrent_api_load"
)
PYTHON_BASE_METADATA_ENV = {
    "PYTHON_VERSION", "PYTHON_SHA256", "PYTHON_PIP_VERSION", "PYTHON_SETUPTOOLS_VERSION",
    "PYTHON_GET_PIP_URL", "PYTHON_GET_PIP_SHA256", "GPG_KEY",
}
PYTHON_BASE_FIXED_ENV = {
    "PATH": "/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}
PACKET_VIP = "203.0.113.53/32"
PACKET_PROTECTED_VIP = "10.250.240.2/32"
PACKET_DNS_UPSTREAM = "1.1.1.1/32"
PACKET_DNS_VPN_VIP = "198.51.100.77/32"
PACKET_LIBPCAP_PACKAGE_VERSION = "1.10.3-1"
PACKET_LIBPCAP_API_VERSION_PREFIX = "libpcap version 1.10.3"
PACKET_DNSMASQ_BASE_VERSION = "2.93-0+fwrouter1~deb12u1"
PACKET_BIND9_DNSUTILS_VERSION = "1:9.18.49-1~deb12u1"
PACKET_IPTABLES_VERSION = "1.8.9-2"
PACKET_CAPTURE_LIMIT = 2048
PACKET_CAPTURE_SNAPLEN = {"tcp": 54, "udp": 42}
PACKET_CAPTURE_SOURCES = {
    f"/tmp/fwrouter-packet-evidence/{name}.pcap": name for name in PACKET_CAPTURE_SNAPLEN
}
PACKET_CONTAINER_EVIDENCE_DIR = "/tmp/fwrouter-packet-evidence"


def _safe_env_field_names(values: Any, *, limit: int = 24) -> list[str]:
    names = sorted({value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value)
                    else "<other-name>" for value in values})
    return names[:limit]


def _redact_public(value: bytes | str, *, limit: int = 16 * 1024) -> str:
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
    text = _PUBLIC_PEM.sub("[REDACTED PEM]", text)
    text = _PUBLIC_BEARER.sub(r"\1[REDACTED]", text)
    text = _PUBLIC_SECRET.sub(r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(/s/)[^/?#\s\"'<>]+", r"\1[REDACTED]", text)
    text = _PUBLIC_UUID.sub("[UUID]", text)
    text = _PUBLIC_EMAIL.sub("[EMAIL]", text)
    encoded = text.encode("utf-8", "replace")
    if len(encoded) > limit:
        marker = b"[truncated]\n"
        encoded = marker[:limit] if limit <= len(marker) else marker + encoded[-(limit - len(marker)):]
    return encoded.decode("utf-8", "replace")


def _docker_exec_capture(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> dict[str, Any]:
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
        return {"exit_code": proc.returncode, "stdout": _redact_public(proc.stdout, limit=8192),
                "stderr": _redact_public(proc.stderr, limit=8192)}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"exit_code": 124, "stdout": "", "stderr": _redact_public(str(exc), limit=2048)}


def packet_capture_copy_code(name: str) -> str:
    """Read one fixed stopped capture from the fixture tmpfs with root-owned bounds."""
    snaplen = PACKET_CAPTURE_SNAPLEN.get(name)
    if snaplen is None:
        raise NotRun("packet capture copy role is not fixed")
    return r'''import os, stat
root_path = "/tmp/fwrouter-packet-evidence"
capture_name = ''' + repr(name) + r''' + ".pcap"
maximum = 24 + ''' + str(PACKET_CAPTURE_LIMIT) + r''' * (16 + ''' + str(snaplen) + r''')
root_fd = -1
capture_fd = -1
def fail(message):
    os.write(2, ("packet capture export refused: " + message + "\n").encode("ascii"))
    raise SystemExit(2)
try:
    root_fd = os.open(root_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    root_info = os.fstat(root_fd)
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or stat.S_IMODE(root_info.st_mode) != 0o700:
        fail("capture directory ownership or mode")
    capture_fd = os.open(capture_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=root_fd)
    before = os.fstat(capture_fd)
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size < 24 or before.st_size > maximum):
        fail("capture file ownership, mode, or size")
    remaining = before.st_size
    while remaining:
        block = os.read(capture_fd, min(65536, remaining))
        if not block:
            fail("capture file ended early")
        view = memoryview(block)
        while view:
            written = os.write(1, view)
            if written <= 0:
                fail("capture output stopped")
            view = view[written:]
        remaining -= len(block)
    if os.read(capture_fd, 1):
        fail("capture file grew while exporting")
    after = os.fstat(capture_fd)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        fail("capture file changed while exporting")
except OSError:
    fail("fixed capture could not be read")
finally:
    if capture_fd >= 0:
        os.close(capture_fd)
    if root_fd >= 0:
        os.close(root_fd)
'''


def _docker_copy_capture(docker: str, container: str, source: str, destination: Path,
                         *, env: dict[str, str]) -> dict[str, Any]:
    try:
        proc = subprocess.run([docker, "cp", f"{container}:{source}", str(destination)], cwd=ROOT,
                              env=env, capture_output=True, timeout=20, check=False)
        result = {"copied": proc.returncode == 0 and destination.is_file(),
                  "exit_code": proc.returncode,
                  "stderr": _redact_public(proc.stderr, limit=2048), "method": "docker-cp"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = {"copied": False, "exit_code": 124, "stderr": _redact_public(str(exc), limit=2048),
                  "method": "docker-cp"}
    if result["copied"]:
        return result
    # Preserve the docker-cp failure and fall back only for fixed harness files.
    if source not in {
        "/tmp/fwrouter-receipts/application-acceptance.xml",
        "/tmp/fwrouter-receipts/application-acceptance.json",
        "/tmp/fwrouter-receipts/native-process-diagnostics.json",
        "/tmp/fwrouter-receipts/worker-service-logs.json",
        "/tmp/fwrouter-receipts/startup-observations.json",
        "/tmp/fwrouter-receipts/state-snapshot.json",
        "/tmp/fwrouter-receipts/runtime-scale-metrics.json",
    }:
        capture_name = PACKET_CAPTURE_SOURCES.get(source)
        if capture_name is None:
            return result
        expected_leaf = f"packet-{capture_name}.pcap.quarantine"
        if destination.name != expected_leaf:
            result["fallback_error"] = "capture quarantine leaf differs from its fixed name"
            return result
        copy_exit_code, copy_stderr = result["exit_code"], result["stderr"]
        try:
            proc = subprocess.run([docker, "exec", container, "python", "-c",
                                   packet_capture_copy_code(capture_name)], cwd=ROOT, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False)
            maximum = 24 + PACKET_CAPTURE_LIMIT * (16 + PACKET_CAPTURE_SNAPLEN[capture_name])
            if proc.returncode != 0 or len(proc.stdout) < 24 or len(proc.stdout) > maximum:
                result.update({"fallback_error": _redact_public(proc.stderr, limit=2048),
                               "fallback_exit_code": proc.returncode,
                               "fallback_method": "docker-exec-bounded-stdout"})
                return result
            try:
                old = destination.lstat()
            except FileNotFoundError:
                old = None
            if old is not None:
                if not (stat.S_ISREG(old.st_mode) or stat.S_ISLNK(old.st_mode)):
                    result["fallback_error"] = "capture quarantine path is not a file"
                    return result
                destination.unlink()
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(proc.stdout)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("capture quarantine write stopped")
                    view = view[written:]
                os.fsync(fd)
                saved = os.fstat(fd)
                if (not stat.S_ISREG(saved.st_mode) or saved.st_uid != os.getuid()
                        or stat.S_IMODE(saved.st_mode) != 0o600 or saved.st_size != len(proc.stdout)):
                    raise OSError("capture quarantine file identity changed")
            finally:
                os.close(fd)
            result.update({"copied": True, "exit_code": 0, "method": "docker-exec-bounded-stdout",
                           "stderr": _redact_public(proc.stderr, limit=2048),
                           "docker_cp_exit_code": copy_exit_code, "docker_cp_stderr": copy_stderr,
                           "docker_cp_method": "docker-cp"})
            return result
        except (OSError, subprocess.TimeoutExpired, NotRun) as exc:
            result.update({"fallback_error": _redact_public(str(exc), limit=2048),
                           "fallback_method": "docker-exec-bounded-stdout"})
            return result
    try:
        proc = subprocess.run([docker, "exec", container, "cat", source], cwd=ROOT, env=env,
                              capture_output=True, timeout=20, check=False)
        if proc.returncode == 0 and len(proc.stdout) <= MAX_RECEIPT_BYTES:
            destination.write_bytes(proc.stdout)
            result.update({"copied": True, "fallback": "bounded-docker-exec-stdout"})
        else:
            result["fallback_error"] = _redact_public(proc.stderr, limit=2048)
            result["fallback_exit_code"] = proc.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["fallback_error"] = _redact_public(str(exc), limit=2048)
    return result


def _write_emergency_junit(destination: Path, message: str) -> None:
    testsuite = ET.Element("testsuite", {"name": "acceptance-harness", "tests": "1",
                                          "failures": "0", "errors": "1", "skipped": "0"})
    testcase = ET.SubElement(testsuite, "testcase", {"classname": "tests.application_acceptance.harness",
                                                       "name": "artifact_export"})
    error = ET.SubElement(testcase, "error", {"message": "acceptance JUnit artifact unavailable"})
    error.text = _redact_public(message, limit=4096)
    ET.ElementTree(testsuite).write(destination, encoding="utf-8", xml_declaration=True)


def _redact_junit_file(path: Path) -> None:
    try:
        tree = ET.parse(path)
    except (OSError, ET.ParseError):
        return
    for element in tree.iter():
        if element.text:
            element.text = _redact_public(element.text, limit=16 * 1024)
        if element.tail:
            element.tail = _redact_public(element.tail, limit=4096)
        for key, value in list(element.attrib.items()):
            if element.tag == "testcase" and key in {"classname", "name"}:
                continue
            element.set(key, _redact_public(value, limit=4096))
    tree.write(path, encoding="utf-8", xml_declaration=True)


class NotRun(RuntimeError):
    """Qualification failed before any acceptance container was started."""


GITHUB_RUN_CONTEXT_FIELDS = {
    "runner_environment": "RUNNER_ENVIRONMENT",
    "runner_os": "RUNNER_OS",
    "repository": "GITHUB_REPOSITORY",
    "source_sha": "GITHUB_SHA",
    "workflow": "GITHUB_WORKFLOW",
    "event": "GITHUB_EVENT_NAME",
    "ref": "GITHUB_REF",
    "run_id": "GITHUB_RUN_ID",
    "attempt": "GITHUB_RUN_ATTEMPT",
}


def github_run_context_mismatches(env: dict[str, str], expected: dict[str, Any]) -> list[str]:
    """Compare a verified run identity with the actual process environment.

    Environment labels are only checked against an independently obtained
    identity; they are never accepted as proof on their own.
    """
    mismatches: list[str] = []
    actual_hosted = env.get("GITHUB_ACTIONS", "").lower() == "true"
    if expected.get("hosted") is not actual_hosted:
        mismatches.append("hosted")
    for field, name in GITHUB_RUN_CONTEXT_FIELDS.items():
        value = expected.get(field)
        actual = env.get(name, "")
        if not isinstance(value, str) or not value or actual != value:
            mismatches.append(field)
    return mismatches


def sha256_file(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.is_symlink():
        raise NotRun(f"input is not a regular non-symlink file: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _under(child: Path, parent: Path) -> bool:
    try:
        child.resolve(strict=True).relative_to(parent.resolve(strict=True))
        return True
    except (OSError, ValueError):
        return False


def hosted_node_name(value: object) -> bool:
    # Each entrypoint also runs standalone, before the project is importable.
    import runpy
    policy = Path(__file__).resolve().parents[2] / "tests/acceptance/host_identity.py"
    return runpy.run_path(str(policy))["hosted_node_name"](value)


def qualify_host(env: dict[str, str], facts: dict[str, Any], markers: tuple[Path, ...] = PRODUCTION_MARKERS) -> list[str]:
    """Check runner layout and real host facts; CI env values alone do not qualify."""
    reasons: list[str] = []
    if env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_ENVIRONMENT") != "github-hosted":
        reasons.append("runner is not explicitly identified as GitHub-hosted")
    if type(facts.get("uid")) is not int or facts["uid"] <= 0:
        reasons.append("root or unknown uid is not an eligible hosted runner")
    if not hosted_node_name(facts.get("hostname")):
        reasons.append("unrecognized hosted runner identity")
    if facts.get("machine_id_matches_production") is True:
        reasons.append("host matches the production machine identity")
    workspace = Path(env.get("GITHUB_WORKSPACE", "/nonexistent"))
    runner_temp = Path(env.get("RUNNER_TEMP", "/nonexistent"))
    if not _under(workspace, Path("/home/runner/work")):
        reasons.append("workspace is outside the hosted runner workspace tree")
    if not _under(ROOT, workspace):
        reasons.append("repository checkout is outside the declared hosted workspace")
    if not _under(runner_temp, Path("/home/runner/work/_temp")):
        reasons.append("runner temp is outside the hosted runner temporary tree")
    try:
        temp_stat = runner_temp.stat()
        workspace_stat = workspace.stat()
        if (temp_stat.st_uid != facts.get("uid") or workspace_stat.st_uid != facts.get("uid")
                or temp_stat.st_mode & 0o022 or workspace_stat.st_mode & 0o022):
            reasons.append("runner temp ownership or permissions are unsafe")
        if workspace.stat().st_dev != temp_stat.st_dev:
            reasons.append("workspace and runner temp do not share the ephemeral runner filesystem")
    except OSError:
        reasons.append("runner workspace or temp does not exist")
    for marker in markers:
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            reasons.append("production marker check failed")
        else:
            reasons.append(f"production marker exists: {marker}")
    if facts.get("workspace_temp_same_device") is not True:
        reasons.append("runner-owned workspace/temp device relationship was not verified")
    if facts.get("hosted_image_marker") is not True:
        reasons.append("known hosted-runner image marker is missing")
    if env.get("DOCKER_HOST"):
        reasons.append("remote Docker daemon endpoint is forbidden")
    # Diagnose new hosted VM naming patterns without exposing a machine name.
    name = facts.get("hostname")
    if (reasons == ["unrecognized hosted runner identity"] and isinstance(name, str)
            and re.fullmatch(r"[a-zA-Z0-9-]{1,63}", name)):
        prefix = next((p for p in ("runnervm", "runner", "fv-az", "ip-10-") if name.lower().startswith(p)), "")
        shape = re.sub("[a-z]", "a", re.sub("[0-9]", "0", name[len(prefix):].lower()))
        reasons[0] += f" (shape={prefix}{shape})"
    return reasons


def validate_binary(path: str, expected_sha: str, runner_temp: Path) -> dict[str, str]:
    if not SHA_RE.fullmatch(expected_sha or ""):
        raise NotRun("binary digest must be a lowercase SHA-256")
    binary = Path(path)
    if not _under(binary, runner_temp):
        raise NotRun(f"binary is outside job-owned runner temp: {binary.name}")
    observed = sha256_file(binary)
    if observed != expected_sha:
        raise NotRun(f"binary digest mismatch: {binary.name}")
    return {"source": str(binary.resolve(strict=True)), "sha256": observed}


def validate_plan_digest(raw: str) -> str:
    if not SHA_RE.fullmatch(raw or ""):
        raise NotRun("FWROUTER_ACCEPTANCE_PLAN_DIGEST must be a lowercase SHA-256 plan digest")
    return raw


def validate_manifest_inputs(env: dict[str, str], runner_temp: Path) -> dict[str, dict[str, str]]:
    base = env.get("FWROUTER_ACCEPTANCE_BASE_IMAGE", "")
    if not BASE_IMAGE_RE.fullmatch(base):
        raise NotRun("base image must be an immutable name@sha256 digest")
    binaries = {
        key: validate_binary(env.get(f"FWROUTER_ACCEPTANCE_{key.upper()}_BINARY", ""),
                             env.get(f"FWROUTER_ACCEPTANCE_{key.upper()}_SHA256", ""), runner_temp)
        for key in ("xray", "mihomo")
    }
    browser_bundle = Path(env.get("FWROUTER_ACCEPTANCE_CHROMIUM_BUNDLE", ""))
    if not _under(browser_bundle, runner_temp):
        raise NotRun("Chromium bundle is outside job-owned runner temp")
    bundle_sha = env.get("FWROUTER_ACCEPTANCE_CHROMIUM_BUNDLE_SHA256", "")
    if not SHA_RE.fullmatch(bundle_sha or "") or sha256_file(browser_bundle) != bundle_sha:
        raise NotRun("Chromium bundle SHA-256 is invalid or mismatched")
    if not SHA_RE.fullmatch(env.get("FWROUTER_ACCEPTANCE_CHROMIUM_BINARY_SHA256", "")):
        raise NotRun("provisioned Chromium executable SHA-256 is invalid")
    binaries["chromium"] = {"source": str(browser_bundle.resolve(strict=True)), "sha256": bundle_sha}
    return binaries


def validate_pinned_python_base_environment(image_inspect: Any, image_ref: str) -> dict[str, str]:
    if not BASE_IMAGE_RE.fullmatch(image_ref or ""):
        raise NotRun("packet base image reference is not immutable")
    if not isinstance(image_inspect, list) or len(image_inspect) != 1 or not isinstance(image_inspect[0], dict):
        raise NotRun("pinned packet base image inspect returned an invalid identity")
    image = image_inspect[0]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(image.get("Id", ""))):
        raise NotRun("pinned packet base image inspect omitted its immutable image id")
    if image.get("Os") != "linux" or image.get("Architecture") != "amd64":
        raise NotRun("pinned packet base image platform differs from Linux amd64")
    expected_digest = image_ref.rsplit("@", 1)[1]
    repo_digests = image.get("RepoDigests")
    if (not isinstance(repo_digests, list)
            or not any(isinstance(item, str) and item.endswith("@" + expected_digest) for item in repo_digests)):
        raise NotRun("packet base image inspect does not retain the requested pinned digest")
    config = image.get("Config")
    raw_env = config.get("Env") if isinstance(config, dict) else None
    if not isinstance(raw_env, list) or len(raw_env) > 32:
        raise NotRun("pinned packet base image environment inventory is invalid")
    observed: dict[str, str] = {}
    allowed_names = set(PYTHON_BASE_METADATA_ENV) | set(PYTHON_BASE_FIXED_ENV) | {"PYTHONDONTWRITEBYTECODE"}
    for entry in raw_env:
        if not isinstance(entry, str) or len(entry) > 8192 or "=" not in entry:
            raise NotRun("pinned packet base image environment entry is invalid")
        key, value = entry.split("=", 1)
        if key in observed or key.lower().endswith(("_secret", "_token", "_password", "_api_key")):
            raise NotRun("pinned packet base image has duplicate or credential-like environment names")
        observed[key] = value
    unexpected = sorted(set(observed) - allowed_names)
    missing_fixed = sorted(set(PYTHON_BASE_FIXED_ENV) - set(observed))
    mismatched_fixed = sorted(key for key, value in PYTHON_BASE_FIXED_ENV.items()
                              if observed.get(key) != value)
    mismatched_optional = ["PYTHONDONTWRITEBYTECODE"] if observed.get("PYTHONDONTWRITEBYTECODE", "1") != "1" else []
    if unexpected or missing_fixed or mismatched_fixed or mismatched_optional:
        raise NotRun("pinned packet base image environment differs from approved names "
                     f"unexpected_names={_safe_env_field_names(unexpected, limit=16)} "
                     f"missing_fixed_names={missing_fixed} "
                     f"mismatched_fixed_names={mismatched_fixed + mismatched_optional}")
    return {key: observed[key] for key in sorted(PYTHON_BASE_METADATA_ENV) if key in observed}


def _safe_source(relative: str) -> bool:
    path = Path(relative)
    if (relative not in KERNEL_SCRIPT_SOURCES
            and not any(relative == prefix.rstrip("/") or relative.startswith(prefix) for prefix in ALLOWED_PREFIXES)):
        return False
    if any(part.lower() in FORBIDDEN_PARTS for part in path.parts):
        return False
    if any(part.lower().startswith(".env") and part.lower() != ".env.example" for part in path.parts):
        return False
    if any(part.lower().endswith(FORBIDDEN_SUFFIXES) for part in path.parts):
        return False
    return not path.is_absolute() and ".." not in path.parts


def _extract_browser_bundle(archive_path: Path, destination: Path) -> str:
    executable = "chrome-linux64/chrome"
    if destination.exists() or destination.is_symlink():
        raise NotRun("browser bundle destination must not already exist")
    destination.mkdir(mode=0o700, parents=True)
    total = 0
    count = 0
    try:
        with tarfile.open(archive_path, mode="r:*") as archive:
            for member in archive:
                count += 1
                if count > 50000:
                    raise NotRun("Chromium bundle contains too many entries")
                name = Path(member.name)
                if name.is_absolute() or ".." in name.parts or not name.parts:
                    raise NotRun("Chromium bundle contains an unsafe path")
                if not (member.isdir() or member.isfile()) or member.issym() or member.islnk():
                    raise NotRun("Chromium bundle contains a link or special file")
                total += member.size
                if total > 2 * 1024 * 1024 * 1024:
                    raise NotRun("Chromium bundle exceeds the expanded size limit")
                target = destination.joinpath(*name.parts)
                if member.isdir():
                    target.mkdir(mode=0o755, parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                stream = archive.extractfile(member)
                if stream is None:
                    raise NotRun("Chromium bundle file could not be read")
                with stream, target.open("xb") as output:
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
    except (tarfile.TarError, OSError) as exc:
        raise NotRun("Chromium bundle is not a readable safe tar archive") from exc
    browser = destination / executable
    if not browser.is_file() or browser.is_symlink() or not os.access(browser, os.X_OK):
        raise NotRun("Chromium bundle lacks chrome-linux64/chrome")
    return sha256_file(browser)


def export_build_context(root: Path, destination: Path, *, tracked: list[str], binaries: dict[str, Path],
                         browser_bundle: Path, source_revision: str) -> dict[str, str]:
    """Copy only reviewed source paths and hash-checked native inputs into a private context."""
    if destination.exists() or destination.is_symlink():
        raise NotRun("build context destination must not already exist")
    destination.mkdir(mode=0o700, parents=True)
    ui_digest = hashlib.sha256()
    source_digest = hashlib.sha256()
    for relative in sorted(set(tracked)):
        if not _safe_source(relative):
            raise NotRun(f"tracked source is outside acceptance allowlist: {relative}")
        source = root / relative
        if source.is_symlink() or not source.is_file() or not source.resolve().is_relative_to(root.resolve()):
            raise NotRun(f"allowlisted source is missing or symlinked: {relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        source_mode = source.stat().st_mode
        target.chmod(0o755 if source_mode & 0o111 else 0o644)
        if sha256_file(source) != sha256_file(target):
            raise NotRun(f"build context copy digest mismatch: {relative}")
        source_digest.update(relative.encode("utf-8") + b"\0")
        source_digest.update(target.read_bytes())
        if relative.startswith("ui/"):
            ui_digest.update(relative.encode("utf-8") + b"\0")
            ui_digest.update(target.read_bytes())
    for name in ("xray", "mihomo"):
        source = binaries[name]
        if source.is_symlink() or not source.is_file():
            raise NotRun(f"native binary input missing: {name}")
        target = destination / "native" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o755)
    executable_sha = _extract_browser_bundle(browser_bundle, destination / "native/chromium")
    if not (destination / "tests/acceptance/Dockerfile").is_file():
        raise NotRun("allowlisted build context lacks acceptance Dockerfile")
    source_manifest_sha256 = source_digest.hexdigest()
    sidecar = {
        "source_revision": source_revision,
        "ui_tree_sha256": ui_digest.hexdigest(),
        "source_manifest_sha256": source_manifest_sha256,
    }
    (destination / ".fwrouter-acceptance-revision").write_text(
        json.dumps(sidecar, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    (destination / ".fwrouter-acceptance-revision").chmod(0o444)
    return {**sidecar, "chromium_executable_sha256": executable_sha}


def validate_compose_config(config: dict[str, Any], *, run_id: str, profile_path: Path,
                            kernel_preflight: bool = False, base_image_ref: str,
                            application_dockerfile: str) -> None:
    services = config.get("services")
    networks = config.get("networks")
    if not isinstance(services, dict) or set(services) != {"application"}:
        raise NotRun("Compose must define exactly the application service")
    if not isinstance(networks, dict) or set(networks) != {"isolated"}:
        raise NotRun("Compose must define exactly one isolated network")
    service = services["application"]
    build = service.get("build", {})
    build_args = build.get("args") if isinstance(build, dict) else None
    if (not isinstance(build, dict) or not isinstance(build_args, dict)
            or not isinstance(base_image_ref, str) or not base_image_ref
            or not isinstance(application_dockerfile, str) or not application_dockerfile
            or build.get("dockerfile") != application_dockerfile
            or build_args.get("BASE_IMAGE") != base_image_ref):
        raise NotRun("application image base or Dockerfile differs from the selected profile")
    forbidden_fields = {"env_file", "secrets", "configs", "volumes_from", "extra_hosts",
                        "sysctls", "runtime", "devices", "pid", "ipc", "privileged"}
    if forbidden_fields & service.keys():
        raise NotRun("Compose contains an unreviewed host/runtime integration field")
    if service.get("privileged") or service.get("network_mode") or service.get("pid") or service.get("ipc"):
        raise NotRun("privileged/host namespace modes are forbidden")
    if service.get("ports") or service.get("devices"):
        raise NotRun("host ports and devices are forbidden")
    expected_cap_add = ["NET_ADMIN"] if kernel_preflight else None
    if service.get("cap_add") != expected_cap_add:
        raise NotRun("container capabilities differ from the selected acceptance profile")
    if service.get("cap_drop") != ["ALL"] or service.get("read_only") is not True:
        raise NotRun("container must drop all capabilities and use a read-only root")
    if service.get("security_opt") != ["no-new-privileges:true"] or service.get("init") is not True:
        raise NotRun("Compose must enable no-new-privileges and the init process")
    expected_user = "0:0" if kernel_preflight else "10001:10001"
    if service.get("user") != expected_user:
        raise NotRun("container uid differs from the selected acceptance profile")
    if service.get("restart") != "no":
        raise NotRun("automatic restart is forbidden")
    if service.get("command") != ["-c", "import signal; signal.pause()"]:
        raise NotRun("application container must remain idle until bounded preflight")
    if kernel_preflight:
        if {"FWROUTER_KERNEL_PREFLIGHT", "FWROUTER_KERNEL_PACKET", "DEBIAN_SNAPSHOT"} & build_args.keys():
            raise NotRun("kernel profile cannot request an ad hoc package-install image layer")
    elif {"FWROUTER_KERNEL_PREFLIGHT", "FWROUTER_KERNEL_PACKET", "DEBIAN_SNAPSHOT"} & build_args.keys():
        raise NotRun("ordinary profile cannot request a kernel-tools image layer")
    labels = service.get("labels", {})
    if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id:
        raise NotRun("Compose ownership labels do not match this run")
    attached = service.get("networks")
    if (not isinstance(attached, dict) or set(attached) != {"isolated"}
            or not isinstance(attached.get("isolated"), dict)):
        raise NotRun("application must attach only to the isolated internal network")
    if attached["isolated"].get("ipv4_address") != GENERAL_NETWORK["address"]:
        raise NotRun("application handoff address differs from its fixed isolated assignment")
    isolated = networks["isolated"]
    if not isinstance(isolated, dict):
        raise NotRun("Compose isolated network definition is invalid")
    ipam = isolated.get("ipam") if isinstance(isolated, dict) else None
    ipam_config = ipam.get("config") if isinstance(ipam, dict) else None
    if (isolated.get("internal") is not True or isolated.get("enable_ipv6") is not False
            or not isinstance(ipam_config, list) or len(ipam_config) != 1
            or not isinstance(ipam_config[0], dict)
            or ipam_config[0].get("subnet") != GENERAL_NETWORK["subnet"]
            or ipam_config[0].get("gateway") != GENERAL_NETWORK["gateway"]):
        raise NotRun("Compose network must use the exact internal handoff subnet and gateway")
    network_labels = networks["isolated"].get("labels", {})
    if network_labels.get(OWNER_LABEL) != OWNER_VALUE or network_labels.get(RUN_LABEL) != run_id:
        raise NotRun("isolated network ownership labels do not match this run")
    mounts = service.get("volumes", [])
    if len(mounts) != 1:
        raise NotRun("only the read-only per-run profile bind mount is allowed")
    mount = mounts[0]
    if mount.get("target") != "/run/fwrouter-acceptance/profile.json" or mount.get("read_only") is not True:
        raise NotRun("profile mount must be the sole read-only host bind")
    if Path(mount.get("source", "")).resolve() != profile_path.resolve():
        raise NotRun("profile mount source is not owned by this acceptance run")
    memory_value = str(service.get("mem_limit", "0")).lower()
    scale = 1024 ** ("kmgt".find(memory_value[-1]) + 1) if memory_value[-1:] in "kmgt" else 1
    try:
        memory = int(float(memory_value[:-1] if scale > 1 else memory_value) * scale)
    except ValueError:
        memory = 0
    if memory <= 0 or memory > APPLICATION_MEMORY_LIMIT_BYTES or int(service.get("pids_limit", 0)) not in range(1, 257):
        raise NotRun("container resource limits are missing or exceed policy")
    swap_limit = str(service.get("memswap_limit", "")).lower()
    if not swap_limit:
        raise NotRun("container swap limit must be explicit")
    swap_scale = 1024 ** ("kmgt".find(swap_limit[-1]) + 1) if swap_limit[-1:] in "kmgt" else 1
    try:
        swap_bytes = int(float(swap_limit[:-1] if swap_scale > 1 else swap_limit) * swap_scale)
    except ValueError:
        swap_bytes = 0
    if swap_bytes != memory:
        raise NotRun("container swap must remain disabled with an explicit limit equal to memory")
    try:
        cpus = float(service.get("cpus", 0))
    except (TypeError, ValueError) as exc:
        raise NotRun("container CPU limit is invalid") from exc
    if cpus <= 0 or cpus > 2:
        raise NotRun("container CPU limit is missing or exceeds policy")
    tmpfs = service.get("tmpfs")
    if isinstance(tmpfs, list) and len(tmpfs) == 1 and isinstance(tmpfs[0], str):
        tmpfs_spec = tmpfs[0]
    elif isinstance(tmpfs, dict) and set(tmpfs) == {"/tmp"}:
        tmpfs_spec = "/tmp:" + str(tmpfs["/tmp"])
    else:
        raise NotRun("Compose must configure exactly one /tmp tmpfs")
    if not tmpfs_spec.startswith("/tmp:"):
        raise NotRun("Compose tmpfs target must be /tmp")
    tmpfs_options = tmpfs_spec.partition(":")[2].lower()
    tmpfs_size_match = re.search(r"(?:^|,)size=(\d+)([kmg]?)", tmpfs_options)
    if not all(flag in tmpfs_options for flag in ("noexec", "nosuid", "nodev")) or not tmpfs_size_match:
        raise NotRun("Compose /tmp tmpfs requires noexec/nosuid/nodev and an explicit size")
    compose_tmpfs_size = int(tmpfs_size_match.group(1)) * 1024 ** {"": 0, "k": 1, "m": 2, "g": 3}[tmpfs_size_match.group(2)]
    if not 1 <= compose_tmpfs_size <= 512 * 1024 * 1024:
        raise NotRun("Compose /tmp tmpfs exceeds the 512 MiB limit")
    environment = service.get("environment", {})
    allowed_environment = {
        "FWROUTER_ENVIRONMENT", "FWROUTER_STATE_DIR", "FWROUTER_STARTUP_TASKS_ENABLED",
        "FWROUTER_ACCEPTANCE_PROFILE", "FWROUTER_XRAY_BINARY", "FWROUTER_MIHOMO_BINARY",
        "FWROUTER_BROWSER_EXECUTABLE", "FWROUTER_CHROMIUM_BINARY",
        "FWROUTER_APPLICATION_ACCEPTANCE_ROOT", "FWROUTER_ACCEPTANCE_RECEIPT_PATH",
        "PLAYWRIGHT_BROWSERS_PATH", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "PYTHONDONTWRITEBYTECODE", "HOME",
    }
    if not isinstance(environment, dict) or set(environment) != allowed_environment:
        raise NotRun("Compose environment contains missing or unreviewed variables")
    if environment.get("FWROUTER_ENVIRONMENT") != "test" or environment.get("FWROUTER_STARTUP_TASKS_ENABLED") != "0":
        raise NotRun("test environment and disabled startup tasks are required")
    if environment.get("FWROUTER_ACCEPTANCE_PROFILE") != "/run/fwrouter-acceptance/profile.json":
        raise NotRun("read-only acceptance profile path is required")
    if environment.get("FWROUTER_ACCEPTANCE_RECEIPT_PATH") != "/tmp/fwrouter-receipts/application-acceptance.json":
        raise NotRun("bounded acceptance receipt path is required")
    expected_environment = {
        "FWROUTER_STATE_DIR": "/tmp/fwrouter-acceptance-state",
        "FWROUTER_XRAY_BINARY": "/opt/fwrouter-test/bin/xray",
        "FWROUTER_MIHOMO_BINARY": "/opt/fwrouter-test/bin/mihomo",
        "FWROUTER_BROWSER_EXECUTABLE": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
        "FWROUTER_CHROMIUM_BINARY": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
        "FWROUTER_APPLICATION_ACCEPTANCE_ROOT": "/tmp/fwrouter-application-acceptance",
        "PLAYWRIGHT_BROWSERS_PATH": "/opt/fwrouter-test/playwright-browsers",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": "/tmp/fwrouter-home",
    }
    if any(environment.get(key) != value for key, value in expected_environment.items()):
        raise NotRun("Compose paths or test-process controls do not match the acceptance contract")
    if "/var/lib/fwrouter-v2" in json.dumps(config) or "/opt/fwrouter-api/.env" in json.dumps(config):
        raise NotRun("production state or dotenv paths are forbidden")


def stopped_container_confinement_summary(value: Any) -> dict[str, Any]:
    """Return only allowlisted stopped-container confinement fields, never Env or Mounts."""
    config_raw = value.get("Config") if isinstance(value, dict) else None
    host_raw = value.get("HostConfig") if isinstance(value, dict) else None
    state_raw = value.get("State") if isinstance(value, dict) else None
    config = config_raw if isinstance(config_raw, dict) else {}
    host = host_raw if isinstance(host_raw, dict) else {}
    state = state_raw if isinstance(state_raw, dict) else {}

    def safe_mode(item: Any, limit: int = 96) -> str | None:
        if item is None:
            return None
        if not isinstance(item, str) or len(item) > limit or not re.fullmatch(r"[A-Za-z0-9_.:-]*", item):
            return "<invalid>"
        return item

    def safe_names(item: Any) -> tuple[list[str] | None, int | None]:
        if item is None:
            return None, None
        if not isinstance(item, list):
            return None, None
        count = len(item)
        values = [safe_mode(value, 48) or "" for value in item[:16]]
        if count > 16:
            values.append("<truncated>")
        return values, count

    cap_add, cap_add_count = safe_names(host.get("CapAdd"))
    cap_drop, cap_drop_count = safe_names(host.get("CapDrop"))
    devices = host.get("Devices")
    devices_count = len(devices) if isinstance(devices, list) else None
    return {
        "schema": "fwrouter-stopped-container-confinement/v1",
        "state": safe_mode(state.get("Status"), 32),
        "user": safe_mode(config.get("User"), 48),
        "readonly_rootfs": host.get("ReadonlyRootfs") if isinstance(host.get("ReadonlyRootfs"), bool) else None,
        "privileged": host.get("Privileged") if isinstance(host.get("Privileged"), bool) else None,
        "cap_add": cap_add, "cap_add_count": cap_add_count,
        "cap_drop": cap_drop, "cap_drop_count": cap_drop_count,
        "pid_mode": safe_mode(host.get("PidMode")),
        "ipc_mode": safe_mode(host.get("IpcMode")),
        "network_mode": safe_mode(host.get("NetworkMode")),
        "devices_count": devices_count,
        "devices_present": bool(devices) if isinstance(devices, (list, tuple, dict)) else None,
        "port_bindings_present": bool(host.get("PortBindings")),
    }


def validate_container_inspect(value: dict[str, Any], *, project: str, run_id: str, profile_path: Path,
                               image_id: str | None = None, kernel_preflight: bool = False) -> None:
    if not isinstance(value, dict) or not value.get("Id"):
        raise NotRun("container inspect did not return one concrete container")
    config = value.get("Config")
    host = value.get("HostConfig")
    state = value.get("State")
    if not isinstance(config, dict) or not isinstance(host, dict) or not isinstance(state, dict):
        raise NotRun("container inspect omitted required config, host, or state sections")
    labels = config.get("Labels", {})
    if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id or labels.get("com.docker.compose.project") != project:
        raise NotRun("created container labels do not prove this run owns it")
    if state.get("Status") != "created":
        raise NotRun("container must remain stopped until confinement inspection passes")
    expected_user = "0:0" if kernel_preflight else "10001:10001"
    if config.get("User") != expected_user:
        raise NotRun("container user differs from the selected acceptance profile")
    if host.get("ReadonlyRootfs") is not True:
        raise NotRun("container root filesystem is not read-only")
    if config.get("Entrypoint") != ["python"] or config.get("Cmd") != ["-c", "import signal; signal.pause()"]:
        raise NotRun("container is not held at the reviewed idle entrypoint")
    if image_id and value.get("Image") != image_id:
        raise NotRun("created container does not use the inspected acceptance image")
    if host.get("Privileged") is not False:
        raise NotRun("container is privileged")
    if host.get("NetworkMode") != f"{project}_isolated":
        raise NotRun("container network namespace is not its owned isolated network")
    cap_add = host.get("CapAdd") or []
    if kernel_preflight:
        # Docker inspect versions may spell this one capability with or without
        # its canonical CAP_ prefix. No other normalization is permitted.
        if cap_add not in (["NET_ADMIN"], ["CAP_NET_ADMIN"]):
            raise NotRun("kernel container CapAdd is not exactly one NET_ADMIN capability")
    elif cap_add != []:
        raise NotRun("ordinary container has added capabilities")
    if host.get("Devices") not in (None, []):
        raise NotRun("container has device mappings")
    if host.get("PidMode") not in (None, ""):
        raise NotRun("container uses a host or named PID namespace")
    if host.get("IpcMode") not in (None, "", "private"):
        raise NotRun("container uses a host or named IPC namespace")
    if host.get("CapDrop") != ["ALL"]:
        raise NotRun("runtime CapDrop is not exactly ALL")
    if "no-new-privileges:true" not in (host.get("SecurityOpt") or []):
        raise NotRun("runtime no-new-privileges policy is missing")
    if host.get("PortBindings"):
        raise NotRun("container has published host ports")
    mounts = value.get("Mounts", [])
    binds = [mount for mount in mounts if mount.get("Type") == "bind"]
    tmpfs = [mount for mount in mounts if mount.get("Type") == "tmpfs"]
    # Docker Engine may expose tmpfs only in HostConfig.Tmpfs and omit it from
    # the runtime Mounts array. Accept either inspect representation, while
    # keeping the exact profile bind and independently validating HostConfig
    # below. Never permit any other mount type or destination.
    if (len(mounts) not in (1, 2) or len(binds) != 1 or len(tmpfs) > 1
            or any(mount.get("Type") not in {"bind", "tmpfs"} for mount in mounts)
            or binds[0].get("Destination") != "/run/fwrouter-acceptance/profile.json"
            or (tmpfs and (tmpfs[0].get("Destination") != "/tmp" or tmpfs[0].get("RW") is not True))):
        raise NotRun("runtime container has unexpected host mounts")
    if tmpfs:
        tmpfs_mode = tmpfs[0].get("Mode", "").lower()
        if not all(flag in tmpfs_mode for flag in ("noexec", "nosuid", "nodev")):
            raise NotRun("/tmp tmpfs lacks noexec/nosuid/nodev restrictions")
    mount = binds[0]
    if mount.get("Destination") != "/run/fwrouter-acceptance/profile.json" or mount.get("RW") is not False:
        raise NotRun("runtime profile mount is not read-only")
    if Path(mount.get("Source", "")).resolve() != profile_path.resolve():
        raise NotRun("runtime mount source is not this run's profile")
    if (host.get("PidsLimit", 0) not in range(1, 257)
            or host.get("Memory", 0) not in range(1, APPLICATION_MEMORY_LIMIT_BYTES + 1)):
        raise NotRun("runtime resource cgroup limits are missing or excessive")
    if host.get("MemorySwap", 0) != host.get("Memory", 0):
        raise NotRun("runtime swap must remain disabled with an explicit limit equal to memory")
    if host.get("NanoCpus", 0) not in range(1, 2_000_000_001):
        raise NotRun("runtime CPU cgroup limit is missing or excessive")
    tmpfs_config = host.get("Tmpfs", {})
    if not isinstance(tmpfs_config, dict) or set(tmpfs_config) != {"/tmp"}:
        raise NotRun("runtime HostConfig does not preserve the bounded /tmp tmpfs")
    option_text = str(tmpfs_config["/tmp"]).lower()
    if not all(flag in option_text for flag in ("noexec", "nosuid", "nodev")):
        raise NotRun("runtime HostConfig tmpfs options differ from policy")
    size_match = re.search(r"(?:^|,)size=(\d+)([kmg]?)", option_text)
    if not size_match:
        raise NotRun("runtime /tmp size limit is not inspectable")
    tmpfs_size = int(size_match.group(1)) * 1024 ** {"": 0, "k": 1, "m": 2, "g": 3}[size_match.group(2)]
    if not 1 <= tmpfs_size <= 512 * 1024 * 1024:
        raise NotRun("runtime /tmp tmpfs exceeds the 512 MiB limit")
    allowed_env = {
        "PATH", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "FWROUTER_ENVIRONMENT", "FWROUTER_STATE_DIR",
        "FWROUTER_STARTUP_TASKS_ENABLED", "FWROUTER_ACCEPTANCE_PROFILE", "FWROUTER_XRAY_BINARY",
        "FWROUTER_MIHOMO_BINARY", "FWROUTER_BROWSER_EXECUTABLE", "FWROUTER_CHROMIUM_BINARY",
        "FWROUTER_APPLICATION_ACCEPTANCE_ROOT", "FWROUTER_ACCEPTANCE_RECEIPT_PATH",
        "PLAYWRIGHT_BROWSERS_PATH", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "HOME", "LANG", "LC_ALL",
        "PYTHON_VERSION", "PYTHON_SHA256", "PYTHON_PIP_VERSION", "PYTHON_SETUPTOOLS_VERSION",
        "PYTHON_GET_PIP_URL", "PYTHON_GET_PIP_SHA256", "GPG_KEY",
    }
    env_keys = {str(item).split("=", 1)[0] for item in config.get("Env", [])}
    if env_keys - allowed_env:
        raise NotRun("container environment contains unreviewed variables")
    attached = value.get("NetworkSettings", {}).get("Networks", {})
    if set(attached) != {f"{project}_isolated"}:
        raise NotRun("runtime container is attached to an unexpected network")
    runtime_network = attached[f"{project}_isolated"]
    if not isinstance(runtime_network, dict):
        raise NotRun("runtime container network attachment is malformed")
    observed_address = runtime_network.get("IPAddress")
    observed_gateway = runtime_network.get("Gateway")
    if ((observed_address and observed_address != GENERAL_NETWORK["address"])
            or (observed_gateway and observed_gateway != GENERAL_NETWORK["gateway"])):
        raise NotRun("runtime container handoff address/gateway differs from the fixed profile")
    for key in env_keys:
        if key.lower().endswith(("_secret", "_token", "_password", "_api_key")):
            raise NotRun("container environment exposes a credential-like variable")


def validate_network_inspect(value: dict[str, Any], *, project: str, run_id: str,
                             container_id: str | None = None,
                             require_container_attached: bool = False) -> None:
    if not isinstance(value, dict) or value.get("Name") != f"{project}_isolated":
        raise NotRun("network inspect does not identify this suite's isolated network")
    labels = value.get("Labels", {})
    if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id:
        raise NotRun("isolated network ownership labels do not match this run")
    if value.get("Internal") is not True or value.get("EnableIPv6") is True or value.get("Options", {}).get("com.docker.network.bridge.enable_ip_masquerade") == "true":
        raise NotRun("runtime network can route outside the isolated test boundary")
    ipam = value.get("IPAM")
    ipam_rows = ipam.get("Config") if isinstance(ipam, dict) else None
    if (not isinstance(ipam_rows, list) or len(ipam_rows) != 1
            or not isinstance(ipam_rows[0], dict)
            or ipam_rows[0].get("Subnet") != GENERAL_NETWORK["subnet"]
            or ipam_rows[0].get("Gateway") != GENERAL_NETWORK["gateway"]):
        raise NotRun("runtime isolated network subnet/gateway differs from the fixed handoff contract")
    attached = value.get("Containers", {})
    if not isinstance(attached, dict):
        raise NotRun("isolated network attachment inventory is invalid")
    if container_id and attached and set(attached) != {container_id}:
        raise NotRun("isolated network has an unexpected attached container")
    if container_id and require_container_attached and set(attached) != {container_id}:
        raise NotRun("started acceptance container is missing from the isolated network inventory")
    if container_id and require_container_attached:
        endpoint = attached.get(container_id)
        if (not isinstance(endpoint, dict)
                or endpoint.get("IPv4Address") != f'{GENERAL_NETWORK["address"]}/24'):
            raise NotRun("started application handoff address differs from the fixed isolated assignment")
    if not container_id and attached:
        raise NotRun("isolated network has an unexpected attached container")


def general_network_host_preflight() -> dict[str, Any]:
    """Refuse the fixed general-profile subnet when the runner already routes it."""
    ip = shutil.which("ip", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not ip:
        raise NotRun("host iproute2 is required for fixed isolated-subnet collision checks")
    try:
        result = subprocess.run([ip, "-j", "-4", "route", "show", "table", "all"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False,
                                env={"PATH": "/usr/sbin:/sbin:/usr/bin:/bin", "LANG": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("host route table could not be inspected before isolated network setup") from exc
    if result.returncode or len(result.stdout) > 256 * 1024 or len(result.stderr) > 4096:
        raise NotRun("host route table is unavailable or exceeds the isolated-subnet preflight bound")
    try:
        routes = json.loads(result.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NotRun("host route table is not valid bounded JSON") from exc
    if not isinstance(routes, list):
        raise NotRun("host route table has an unexpected shape")
    fixed = ipaddress.ip_network(GENERAL_NETWORK["subnet"])
    overlaps: list[str] = []
    for route in routes:
        if not isinstance(route, dict):
            raise NotRun("host route table contains an invalid entry")
        destination = route.get("dst")
        if destination in (None, "default"):
            continue
        try:
            network = ipaddress.ip_network(destination, strict=False)
        except (TypeError, ValueError) as exc:
            raise NotRun("host route table contains an unparseable destination") from exc
        if network.version == fixed.version and network.overlaps(fixed):
            overlaps.append(str(network))
    if overlaps:
        raise NotRun("fixed isolated handoff subnet overlaps an existing hosted-runner route")
    return {"subnet": str(fixed), "overlapping_route_count": 0}


def packet_host_preflight() -> dict[str, Any]:
    """Read-only host checks before Docker creates the fixed packet subnets."""
    ip = shutil.which("ip", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not ip:
        raise NotRun("host iproute2 is required for fixed packet-subnet collision checks")
    try:
        route_result = subprocess.run([ip, "-j", "-4", "route", "show", "table", "all"],
                                       capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("host route table could not be inspected before packet setup") from exc
    if route_result.returncode or len(route_result.stdout) > 256 * 1024:
        raise NotRun("host route table is unavailable or exceeds the packet preflight bound")
    try:
        routes = json.loads(route_result.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NotRun("host route table is not valid bounded JSON") from exc
    if not isinstance(routes, list):
        raise NotRun("host route table has an unexpected shape")
    subnets = {name: ipaddress.ip_network(spec["subnet"]) for name, spec in PACKET_NETWORKS.items()}
    fixed_targets = {"service": ipaddress.ip_network(PACKET_VIP),
                     "protected": ipaddress.ip_network(PACKET_PROTECTED_VIP),
                     "dns_upstream": ipaddress.ip_network(PACKET_DNS_UPSTREAM),
                     "dns_vpn_service": ipaddress.ip_network(PACKET_DNS_VPN_VIP)}
    observed_routes = []
    for route in routes:
        if not isinstance(route, dict):
            raise NotRun("host route table contains an invalid entry")
        destination = route.get("dst")
        if destination in (None, "default"):
            continue
        try:
            network = ipaddress.ip_network(destination, strict=False)
        except (TypeError, ValueError) as exc:
            raise NotRun("host route table contains an unparseable destination") from exc
        observed_routes.append(str(network))
        for name, subnet in subnets.items():
            if network.version == subnet.version and network.overlaps(subnet):
                raise NotRun(f"fixed packet {name} subnet overlaps a hosted-runner route")
        for name, target in fixed_targets.items():
            if network.version == target.version and network.overlaps(target):
                raise NotRun(f"fixed packet {name} endpoint overlaps a hosted-runner route")
    route_bytes = json.dumps(sorted(routes, key=lambda row: json.dumps(
        row, sort_keys=True, separators=(",", ":"))), sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    nft = shutil.which("nft", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not nft:
        raise NotRun("host nftables CLI is required for read-only packet firewall snapshots")
    try:
        sudo = shutil.which("sudo", path="/usr/bin:/bin")
        if not sudo:
            raise NotRun("host sudo is required for the bounded read-only nftables snapshot")
        nft_result = subprocess.run([sudo, "-n", nft, "-j", "list", "ruleset"], capture_output=True,
                                     timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("host nftables ruleset could not be inspected before packet setup") from exc
    if nft_result.returncode or len(nft_result.stdout) > 1024 * 1024:
        raise NotRun("host nftables ruleset is unavailable or exceeds the packet snapshot bound")
    try:
        nft_value = json.loads(nft_result.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NotRun("host nftables ruleset is not valid bounded JSON") from exc
    nft_rows = nft_value.get("nftables") if isinstance(nft_value, dict) else None
    if not isinstance(nft_rows, list):
        raise NotRun("host nftables ruleset has an unexpected shape")

    def stable_nft(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: stable_nft(item) for key, item in sorted(value.items())
                    if key not in {"handle", "packets", "bytes", "counter"}}
        if isinstance(value, list):
            return [stable_nft(item) for item in value]
        return value

    semantic_nft = [stable_nft(row) for row in nft_rows
                    if isinstance(row, dict) and "metainfo" not in row]
    nft_bytes = json.dumps(semantic_nft, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema": "fwrouter-packet-host-preflight/v1",
        "host_netns_inode_sha256": hashlib.sha256(
            str(os.stat("/proc/self/ns/net").st_ino).encode("ascii")).hexdigest(),
        "route_count": len(routes),
        "route_snapshot_sha256": hashlib.sha256(route_bytes).hexdigest(),
        "firewall_snapshot_sha256": hashlib.sha256(nft_bytes).hexdigest(),
        "firewall_object_count": len(semantic_nft),
        "checked_subnets": {**{name: spec["subnet"] for name, spec in PACKET_NETWORKS.items()},
                            **{name: str(target) for name, target in fixed_targets.items()}},
        "overlap_check": "passed",
    }


def validate_packet_service_fields(service_name: str, service: Any,
                                   expected_keys: set[str]) -> None:
    optional_null_fields = {"entrypoint"}
    if not isinstance(service, dict):
        raise NotRun(f"packet service fields differ from the closed three-role Compose contract role={service_name}")
    if "entrypoint" in service and service["entrypoint"] is not None:
        raise NotRun("packet service must inherit the fixed image entrypoint")
    observed_keys = set(service)
    allowed_keys = expected_keys | optional_null_fields
    if observed_keys == expected_keys or observed_keys == expected_keys | {"entrypoint"}:
        return
    # Compose's normalized JSON can include version-dependent defaults.
    # Report only bounded field names, never values, environment data,
    # paths, image references, or mount sources.
    missing_fields = sorted(expected_keys - observed_keys)
    unexpected_fields = sorted(
        key if isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key)
        else "<other-field>"
        for key in observed_keys - allowed_keys
    )
    raise NotRun(
        "packet service fields differ from the closed three-role Compose contract "
        f"role={service_name} missing_fields={missing_fields[:24]} "
        f"unexpected_fields={unexpected_fields[:24]} "
        f"missing_count={len(missing_fields)} unexpected_count={len(observed_keys - allowed_keys)}"
    )


def validate_packet_compose_config(config: dict[str, Any], *, run_id: str,
                                   profile_paths: dict[str, Path], base_image_ref: str) -> None:
    services = config.get("services")
    networks = config.get("networks")
    if not isinstance(services, dict) or set(services) != {"application", "lanclient", "endpoint"}:
        raise NotRun("packet Compose must define exactly router, LAN client, and endpoint")
    if not isinstance(networks, dict) or set(networks) != {"lan", "wan"}:
        raise NotRun("packet Compose must define exactly the two fixed internal networks")
    expected_attachments = {"application": {"lan", "wan"}, "lanclient": {"lan"}, "endpoint": {"wan"}}
    expected_addresses = {
        "application": {"lan": "10.240.0.1", "wan": "198.18.240.1"},
        "lanclient": {"lan": "10.240.0.2"},
        "endpoint": {"wan": "198.18.240.2"},
    }
    expected_service_keys = {
        "application": {"build", "cap_add", "cap_drop", "command", "cpus", "environment", "image", "init",
                        "labels", "mem_limit", "memswap_limit", "networks", "pids_limit", "read_only",
                        "restart", "security_opt", "sysctls", "tmpfs", "user", "volumes"},
        "lanclient": {"cap_add", "cap_drop", "command", "cpus", "environment", "image", "init", "labels",
                      "mem_limit", "memswap_limit", "networks", "pids_limit", "read_only", "restart",
                      "security_opt", "tmpfs", "user", "volumes"},
        "endpoint": {"cap_add", "cap_drop", "command", "cpus", "environment", "image", "init", "labels",
                     "mem_limit", "memswap_limit", "networks", "pids_limit", "read_only", "restart",
                     "security_opt", "sysctls", "tmpfs", "user", "volumes"},
    }
    for service_name, attached_names in expected_attachments.items():
        service = services[service_name]
        expected_keys = expected_service_keys[service_name]
        validate_packet_service_fields(service_name, service, expected_keys)
        forbidden = {"env_file", "secrets", "configs", "volumes_from", "extra_hosts", "devices",
                     "runtime", "privileged", "network_mode", "pid", "ipc", "ports"}
        if forbidden & service.keys() or service.get("privileged"):
            raise NotRun("packet service contains an unreviewed host/runtime integration field")
        if service.get("cap_drop") != ["ALL"] or service.get("read_only") is not True:
            raise NotRun("packet services must drop all capabilities and use a read-only root")
        caps = service.get("cap_add")
        allowed_caps = ["NET_ADMIN", "NET_RAW"] if service_name == "application" else ["NET_ADMIN"]
        if caps != allowed_caps:
            raise NotRun("packet service capabilities differ from their fixed role")
        if service.get("user") != "0:0":
            raise NotRun("packet role must use the fixed isolated root identity")
        if service.get("security_opt") != ["no-new-privileges:true"] or service.get("init") is not True:
            raise NotRun("packet services require no-new-privileges and init")
        if service.get("restart") != "no" or service.get("command") != ["-c", "import signal; signal.pause()"]:
            raise NotRun("packet services must remain at the fixed idle command until verified")
        expected_image = f"fwrouter-acceptance:{run_id}"
        if service.get("image") != expected_image:
            raise NotRun("packet roles must use this run's single source-built image")
        resource_limits = {"application": (APPLICATION_MEMORY_LIMIT_BYTES, 256, 2.0),
                           "lanclient": (256 * 1024 ** 2, 64, 1.0),
                           "endpoint": (384 * 1024 ** 2, 96, 1.0)}[service_name]
        def bytes_value(raw: Any) -> int:
            text = str(raw).strip().lower()
            match = re.fullmatch(r"([0-9]+)([kmg]?)", text)
            if not match:
                return 0
            return int(match.group(1)) * 1024 ** {"": 0, "k": 1, "m": 2, "g": 3}[match.group(2)]
        try:
            cpus = float(service.get("cpus"))
        except (TypeError, ValueError) as exc:
            raise NotRun("packet service CPU limit is invalid") from exc
        memory_limit = bytes_value(service.get("mem_limit"))
        if (memory_limit != resource_limits[0] or bytes_value(service.get("memswap_limit")) != memory_limit
                or service.get("pids_limit") != resource_limits[1] or cpus != resource_limits[2]):
            raise NotRun("packet role resource limits differ from their fixed bounds")
        tmpfs = service.get("tmpfs")
        if isinstance(tmpfs, list) and len(tmpfs) == 1 and isinstance(tmpfs[0], str):
            tmpfs_spec = tmpfs[0]
        elif isinstance(tmpfs, dict) and set(tmpfs) == {"/tmp"}:
            tmpfs_spec = "/tmp:" + str(tmpfs["/tmp"])
        else:
            raise NotRun("packet role must have exactly one bounded temporary filesystem")
        target, separator, option_text = tmpfs_spec.partition(":")
        options = set(option_text.lower().split(","))
        expected_tmpfs_size = {"application": 512 * 1024 ** 2, "lanclient": 32 * 1024 ** 2,
                               "endpoint": 64 * 1024 ** 2}[service_name]
        size = next((bytes_value(item[5:]) for item in options if item.startswith("size=")), 0)
        if (target != "/tmp" or not separator or not {"rw", "noexec", "nosuid", "nodev", "mode=1777"} <= options
                or size != expected_tmpfs_size):
            raise NotRun("packet role temporary filesystem differs from its fixed bound")
        labels = service.get("labels", {})
        if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id:
            raise NotRun("packet service ownership labels do not match this run")
        network_map = service.get("networks")
        if not isinstance(network_map, dict) or set(network_map) != attached_names:
            raise NotRun("packet service network membership differs from its fixed role")
        for network_name, address in expected_addresses[service_name].items():
            if network_map[network_name].get("ipv4_address") != address:
                raise NotRun("packet service address differs from its fixed role assignment")
        mounts = service.get("volumes", [])
        if len(mounts) != 1:
            raise NotRun("packet role must have exactly one read-only profile bind")
        role_key = {"application": "router", "lanclient": "client", "endpoint": "endpoint"}[service_name]
        mount = mounts[0]
        if (mount.get("target") != "/run/fwrouter-acceptance/profile.json"
                or mount.get("read_only") is not True
                or Path(mount.get("source", "")).resolve() != profile_paths[role_key].resolve()):
            raise NotRun("packet role profile bind differs from its owned fixed profile")
        environment = service.get("environment")
        if service_name == "application":
            expected_environment = {
                "FWROUTER_ENVIRONMENT": "test", "FWROUTER_STATE_DIR": "/tmp/fwrouter-acceptance-state",
                "FWROUTER_STARTUP_TASKS_ENABLED": "0", "FWROUTER_ACCEPTANCE_PROFILE": "/run/fwrouter-acceptance/profile.json",
                "FWROUTER_XRAY_BINARY": "/opt/fwrouter-test/bin/xray",
                "FWROUTER_MIHOMO_BINARY": "/opt/fwrouter-test/bin/mihomo",
                "FWROUTER_BROWSER_EXECUTABLE": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
                "FWROUTER_CHROMIUM_BINARY": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
                "FWROUTER_APPLICATION_ACCEPTANCE_ROOT": "/tmp/fwrouter-application-acceptance",
                "FWROUTER_ACCEPTANCE_RECEIPT_PATH": "/tmp/fwrouter-receipts/application-acceptance.json",
                "PLAYWRIGHT_BROWSERS_PATH": "/opt/fwrouter-test/playwright-browsers",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp/fwrouter-home",
            }
        else:
            expected_environment = {
                "FWROUTER_ACCEPTANCE_PROFILE": "/run/fwrouter-acceptance/profile.json",
                "FWROUTER_XRAY_BINARY": "/opt/fwrouter-test/bin/xray",
                "PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp",
            }
        if not isinstance(environment, dict) or environment != expected_environment:
            raise NotRun("packet service environment differs from its fixed no-secret role profile")
    app = services["application"]
    if app.get("sysctls") != {"net.ipv4.ip_forward": "1", "net.ipv4.ip_unprivileged_port_start": "53"}:
        raise NotRun("router namespaced forwarding and unprivileged DNS port sysctls differ from the packet profile")
    if services["endpoint"].get("sysctls") != {"net.ipv4.ip_unprivileged_port_start": "53"}:
        raise NotRun("endpoint must use only the fixed namespaced DNS port sysctl")
    build = app.get("build")
    build_args = build.get("args") if isinstance(build, dict) else None
    if (not isinstance(build_args, dict)
            or build.get("dockerfile") != DEPENDENCY_APPLICATION_DOCKERFILE
            or build_args.get("BASE_IMAGE") != base_image_ref
            or {"FWROUTER_KERNEL_PREFLIGHT", "FWROUTER_KERNEL_PACKET", "DEBIAN_SNAPSHOT"} & build_args.keys()):
        raise NotRun("packet image must use the immutable dependency base and fresh-source overlay")
    for name, spec in PACKET_NETWORKS.items():
        network = networks[name]
        if network.get("internal") is not True or network.get("enable_ipv6") is not False:
            raise NotRun("packet networks must be internal IPv4-only Docker networks")
        labels = network.get("labels", {})
        if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id:
            raise NotRun("packet network labels do not match this run")
        ipam = network.get("ipam", {}).get("config", [])
        if len(ipam) != 1 or ipam[0].get("subnet") != spec["subnet"] or ipam[0].get("gateway") != spec.get("gateway"):
            raise NotRun("packet network IPAM differs from the fixed topology")


def validate_packet_runtime_environment(raw_env: Any, role: str,
                                        inherited_base_env: dict[str, str]) -> None:
    if role not in {"router", "client", "endpoint"}:
        raise NotRun("packet runtime environment role is invalid")
    if (not isinstance(inherited_base_env, dict)
            or set(inherited_base_env) - PYTHON_BASE_METADATA_ENV
            or any(not isinstance(key, str) or not isinstance(value, str) for key, value in inherited_base_env.items())):
        raise NotRun("packet inherited base environment metadata is invalid")
    expected_env = {
        **PYTHON_BASE_FIXED_ENV,
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/workspace/backend",
        "FWROUTER_XRAY_BINARY": "/opt/fwrouter-test/bin/xray",
        "FWROUTER_MIHOMO_BINARY": "/opt/fwrouter-test/bin/mihomo",
        "FWROUTER_BROWSER_EXECUTABLE": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
        "FWROUTER_CHROMIUM_BINARY": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
        "PLAYWRIGHT_BROWSERS_PATH": "/opt/fwrouter-test/playwright-browsers",
        "FWROUTER_ACCEPTANCE_PROFILE": "/run/fwrouter-acceptance/profile.json",
        "HOME": "/tmp/fwrouter-home" if role == "router" else "/tmp",
        **inherited_base_env,
    }
    if role == "router":
        expected_env.update({
            "FWROUTER_ENVIRONMENT": "test", "FWROUTER_STATE_DIR": "/tmp/fwrouter-acceptance-state",
            "FWROUTER_STARTUP_TASKS_ENABLED": "0",
            "FWROUTER_APPLICATION_ACCEPTANCE_ROOT": "/tmp/fwrouter-application-acceptance",
            "FWROUTER_ACCEPTANCE_RECEIPT_PATH": "/tmp/fwrouter-receipts/application-acceptance.json",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        })
    if not isinstance(raw_env, list) or len(raw_env) > 128:
        raise NotRun("packet container environment inventory is invalid")
    observed_env: dict[str, str] = {}
    for entry in raw_env:
        if not isinstance(entry, str) or "=" not in entry or len(entry) > 8192:
            raise NotRun("packet container environment entry is invalid")
        key, item = entry.split("=", 1)
        if key in observed_env or key.lower().endswith(("_secret", "_token", "_password", "_api_key")):
            raise NotRun("packet container environment has duplicate or credential-like entries")
        observed_env[key] = item
    missing = sorted(set(expected_env) - set(observed_env))
    unexpected = sorted(set(observed_env) - set(expected_env))
    mismatched = sorted(key for key in set(expected_env) & set(observed_env)
                        if expected_env[key] != observed_env[key])
    if missing or unexpected or mismatched:
        raise NotRun("packet runtime environment differs from its fixed role and pinned base contract "
                     f"missing_names={_safe_env_field_names(missing)} "
                     f"unexpected_names={_safe_env_field_names(unexpected)} "
                     f"mismatched_names={_safe_env_field_names(mismatched)}")


def validate_packet_container_inspect(value: dict[str, Any], *, project: str, run_id: str,
                                      image_id: str, role: str, profile_path: Path,
                                      inherited_base_env: dict[str, str],
                                      require_networks: bool = False) -> None:
    if role not in {"router", "client", "endpoint"} or not isinstance(value, dict):
        raise NotRun("packet container inspect role is invalid")
    config, host, state = value.get("Config"), value.get("HostConfig"), value.get("State")
    if not isinstance(config, dict) or not isinstance(host, dict) or not isinstance(state, dict):
        raise NotRun("packet container inspect omitted required sections")
    labels = config.get("Labels", {})
    if (labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id
            or labels.get("com.docker.compose.project") != project):
        raise NotRun("packet container ownership labels do not match this run")
    if state.get("Status") not in ({"created", "running"} if require_networks else {"created"}):
        raise NotRun("packet container state is outside its reviewed lifecycle")
    if value.get("Image") != image_id or config.get("User") != "0:0" or host.get("ReadonlyRootfs") is not True:
        raise NotRun("packet container image, user, or root filesystem differs from policy")
    if host.get("Privileged") is not False or host.get("CapDrop") != ["ALL"]:
        raise NotRun("packet container is privileged or does not drop all capabilities")
    expected_sysctls = ({"net.ipv4.ip_forward": "1", "net.ipv4.ip_unprivileged_port_start": "53"}
                        if role == "router" else
                        {"net.ipv4.ip_unprivileged_port_start": "53"} if role == "endpoint" else {})
    observed_sysctls = host.get("Sysctls")
    if ((role == "router" and observed_sysctls != expected_sysctls)
            or (role == "endpoint" and observed_sysctls != expected_sysctls)
            or (role == "client" and observed_sysctls not in (None, {}))):
        raise NotRun("packet container namespaced sysctls differ from the fixed role contract")
    expected_caps = {"NET_ADMIN", "NET_RAW"} if role == "router" else {"NET_ADMIN"}
    observed_caps = host.get("CapAdd") or []
    normalized_caps = {value.removeprefix("CAP_") for value in observed_caps}
    if len(observed_caps) != len(expected_caps) or normalized_caps != expected_caps:
        raise NotRun("packet container effective capability request differs from its role")
    if host.get("Devices") not in (None, []) or host.get("PortBindings"):
        raise NotRun("packet container has device mappings or published ports")
    if host.get("PidMode") not in (None, "") or host.get("IpcMode") not in (None, "", "private"):
        raise NotRun("packet container shares a host or named PID/IPC namespace")
    if "no-new-privileges:true" not in (host.get("SecurityOpt") or []):
        raise NotRun("packet container lacks no-new-privileges")
    if len(host.get("SecurityOpt") or []) != 1:
        raise NotRun("packet container has unreviewed runtime security options")
    if config.get("Entrypoint") != ["python"] or config.get("Cmd") != ["-c", "import signal; signal.pause()"]:
        raise NotRun("packet container command differs from the reviewed idle command")
    expected_resources = {"router": (APPLICATION_MEMORY_LIMIT_BYTES, 2_000_000_000, 256),
                          "client": (256 * 1024 ** 2, 1_000_000_000, 64),
                          "endpoint": (384 * 1024 ** 2, 1_000_000_000, 96)}[role]
    if (host.get("Memory") != expected_resources[0] or host.get("MemorySwap") != expected_resources[0]
            or host.get("NanoCpus") != expected_resources[1] or host.get("PidsLimit") != expected_resources[2]):
        raise NotRun("packet container runtime limits differ from the fixed role bounds")
    validate_packet_runtime_tmpfs(host.get("Tmpfs"), role)
    allowed_network_modes = ({f"{project}_lan", f"{project}_wan"} if role == "router" else
                             {f"{project}_lan"} if role == "client" else {f"{project}_wan"})
    if host.get("NetworkMode") not in allowed_network_modes:
        raise NotRun("packet container primary network mode is not one of its exact owned networks")
    # Docker Engine may report /tmp only in HostConfig.Tmpfs. The exact role
    # size and flags are validated there and independently read from mountinfo.
    validate_packet_runtime_mounts(value.get("Mounts", []), profile_path)
    settings = value.get("NetworkSettings", {}).get("Networks", {})
    expected = {
        "router": {f"{project}_lan": "10.240.0.1", f"{project}_wan": "198.18.240.1"},
        "client": {f"{project}_lan": "10.240.0.2"},
        "endpoint": {f"{project}_wan": "198.18.240.2"},
    }[role]
    if set(settings) != set(expected):
        raise NotRun("packet runtime network attachments differ from the role topology")
    if require_networks:
        for name, address in expected.items():
            if settings[name].get("IPAddress") != address:
                raise NotRun("packet runtime IPv4 address differs from the fixed topology")
    validate_packet_runtime_environment(config.get("Env"), role, inherited_base_env)


def validate_packet_network_inspect(value: dict[str, Any], *, project: str, run_id: str,
                                    network_name: str, attached_ids: set[str] | None = None) -> None:
    if network_name not in PACKET_NETWORKS or not isinstance(value, dict):
        raise NotRun("packet network inspection target is invalid")
    expected_name = f"{project}_{network_name}"
    if value.get("Name") != expected_name or value.get("Internal") is not True or value.get("EnableIPv6") is not False:
        raise NotRun("packet network identity or egress boundary differs from its fixed role")
    labels = value.get("Labels", {})
    if not isinstance(labels, dict):
        raise NotRun("packet network ownership labels are invalid")
    if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id:
        raise NotRun("packet network ownership labels do not match this run")
    options = value.get("Options", {})
    if not isinstance(options, dict):
        raise NotRun("packet network options inventory is invalid")
    if options.get("com.docker.network.bridge.enable_ip_masquerade") == "true":
        raise NotRun("packet network unexpectedly enables masquerading")
    spec = PACKET_NETWORKS[network_name]
    ipam = value.get("IPAM", {}).get("Config", [])
    if (len(ipam) != 1 or ipam[0].get("Subnet") != spec["subnet"]
            or ipam[0].get("Gateway") != spec["gateway"]):
        raise NotRun("packet network inspect IPAM differs from the fixed subnet and gateway")
    attached = value.get("Containers", {})
    if not isinstance(attached, dict):
        raise NotRun("packet network attachment inventory is invalid")
    if attached_ids is not None and set(attached) != attached_ids:
        raise NotRun("packet network attachment inventory differs from owned roles")


def packet_network_inspect_argv(docker: str, project: str, network_name: str) -> list[str]:
    if (network_name not in PACKET_NETWORKS
            or not re.fullmatch(r"fwrouter-acceptance-[0-9a-f]{32}", project)):
        raise NotRun("packet network inspect target is invalid")
    return [docker, "network", "inspect", f"{project}_{network_name}"]


def validate_packet_runtime_tmpfs(host_tmpfs: Any, role: str) -> int:
    expected_sizes = {"router": 512 * 1024 ** 2, "client": 32 * 1024 ** 2,
                      "endpoint": 64 * 1024 ** 2}
    required_flags = {"rw", "noexec", "nosuid", "nodev", "mode=1777"}
    if role not in expected_sizes or not isinstance(host_tmpfs, dict) or set(host_tmpfs) != {"/tmp"}:
        raise NotRun("packet runtime tmpfs is not limited to the fixed /tmp role mount")
    raw = host_tmpfs["/tmp"]
    if not isinstance(raw, str) or not raw or len(raw) > 512:
        raise NotRun("packet runtime tmpfs options have an invalid bounded representation")
    items = [item.strip().lower() for item in raw.split(",")]
    flags = {item for item in items if item in required_flags}
    size_items = [item for item in items if item.startswith("size=")]
    size_bytes = None
    if len(size_items) == 1:
        match = re.fullmatch(r"size=([0-9]{1,10})([kmg]?)", size_items[0])
        if match:
            size_bytes = int(match.group(1)) * 1024 ** {"": 0, "k": 1, "m": 2, "g": 3}[match.group(2)]
    allowed_items = required_flags | set(size_items if size_bytes is not None else ())
    unknown_count = sum(item not in allowed_items for item in items)
    duplicate_count = len(items) - len(set(items))
    if (flags != required_flags or unknown_count or duplicate_count or size_bytes != expected_sizes[role]):
        raise NotRun(
            "packet runtime tmpfs policy mismatch "
            f"role={role} observed_flags={sorted(flags)} "
            f"size_bytes={size_bytes if size_bytes is not None else 'unavailable'} "
            f"unknown_option_count={unknown_count} duplicate_option_count={duplicate_count}"
        )
    return size_bytes


def validate_packet_runtime_mounts(mounts: Any, profile_path: Path) -> None:
    if not isinstance(mounts, list):
        raise NotRun("packet runtime mount inventory is invalid")
    binds = [mount for mount in mounts if isinstance(mount, dict) and mount.get("Type") == "bind"]
    tmpfs = [mount for mount in mounts if isinstance(mount, dict) and mount.get("Type") == "tmpfs"]
    if (len(mounts) not in (1, 2) or len(binds) != 1 or len(tmpfs) > 1
            or any(not isinstance(mount, dict) or mount.get("Type") not in {"bind", "tmpfs"}
                   for mount in mounts)
            or binds[0].get("Destination") != "/run/fwrouter-acceptance/profile.json"
            or binds[0].get("RW") is not False
            or Path(binds[0].get("Source", "")).resolve() != profile_path.resolve()
            or (tmpfs and (tmpfs[0].get("Destination") != "/tmp" or tmpfs[0].get("RW") is not True))):
        raise NotRun("packet runtime mounts differ from one read-only profile bind and optional /tmp tmpfs")
    if tmpfs:
        observed_mode = set(str(tmpfs[0].get("Mode", "")).lower().split(","))
        required_mode = {"noexec", "nosuid", "nodev"}
        if not required_mode <= observed_mode:
            raise NotRun("packet runtime /tmp mount flags differ from fixed tmpfs policy "
                         f"observed_flags={sorted(required_mode & observed_mode)}")


def validate_packet_profile_file(path: Path, *, owner_uid: int) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise NotRun("owned packet role profile is unavailable") from exc
    if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
            or info.st_mode & 0o222 or info.st_size <= 0 or info.st_size > 64 * 1024):
        raise NotRun("owned packet role profile is not the expected owner read-only regular file")


def _packet_container_json(docker: str, container_id: str, args: list[str], *,
                           cwd: Path, env: dict[str, str], timeout: int = 10) -> Any:
    return _docker_json([docker, "exec", container_id, *args], cwd=cwd, env=env, timeout=timeout)


def _packet_container_command(docker: str, container_id: str, args: list[str], *,
                              cwd: Path, env: dict[str, str], timeout: int = 10) -> None:
    try:
        proc = subprocess.run([docker, "exec", container_id, *args], cwd=cwd, env=env,
                              capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("fixed packet namespace command did not complete within its bound") from exc
    if proc.returncode or len(proc.stdout) > 4096 or len(proc.stderr) > 4096:
        raise NotRun("fixed packet namespace command failed or exceeded its output bound")


def packet_tmpfs_mount_probe_code() -> str:
    """Prove the exact writable /tmp tmpfs inside each started packet role."""
    return r'''import json, pathlib, re, stat, sys
raw_role=sys.argv[1] if len(sys.argv)==2 else ""
expected={"router":512*1024**2,"client":32*1024**2,"endpoint":64*1024**2}
role=raw_role if raw_role in expected else "unknown"
def fail(stage,predicate,summary=None):
 result={"status":"failed","role":role,"stage":stage,"predicate":predicate}
 if isinstance(summary,dict): result.update(summary)
 print(json.dumps(result,sort_keys=True,separators=(",",":")))
 raise SystemExit(2)
if role not in expected: fail("role_validation","fixed_role")
try:
 tmp_stat=pathlib.Path("/tmp").lstat()
except OSError:
 fail("tmp_directory_stat","readable_tmp_directory_stat",{"tmp_directory_kind":"unavailable"})
tmp_mode=stat.S_IMODE(tmp_stat.st_mode)
tmp_kind="symlink" if stat.S_ISLNK(tmp_stat.st_mode) else "directory" if stat.S_ISDIR(tmp_stat.st_mode) else "other"
tmp_summary={"tmp_directory_kind":tmp_kind,"tmp_directory_uid":tmp_stat.st_uid,
             "tmp_directory_gid":tmp_stat.st_gid,"tmp_directory_mode":tmp_mode}
if tmp_kind!="directory": fail("tmp_directory_shape","real_directory",tmp_summary)
if tmp_stat.st_uid!=0 or tmp_stat.st_gid!=0: fail("tmp_directory_owner","root_owned_directory",tmp_summary)
if tmp_mode!=0o1777: fail("tmp_directory_mode","sticky_world_writable_1777",tmp_summary)
try:
 lines=pathlib.Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines()
except (OSError,UnicodeError):
 fail("mountinfo_read","readable_ascii_mountinfo")
matches=[]
for line in lines:
 fields=line.split()
 if len(fields)>4 and fields[4].replace("\\040"," ")=="/tmp":
  marker=fields.index("-") if "-" in fields else None
  matches.append((fields,marker if marker is not None and marker+3<len(fields) else None))
def fs_kind(fields,marker):
 return "tmpfs" if marker is not None and fields[marker+1]=="tmpfs" else "other"
if len(matches)!=1:
 fail("mount_shape","exactly_one_tmp_mount",{"tmp_mount_count":len(matches),
      "filesystem_types":sorted({fs_kind(fields,marker) for fields,marker in matches})[:2]})
fields,marker=matches[0]
if marker is None: fail("mount_shape","complete_mountinfo_record",{"tmp_mount_count":1,"filesystem_types":["other"]})
if fields[marker+1]!="tmpfs": fail("filesystem","tmpfs_required",{"tmp_mount_count":1,"filesystem_types":["other"]})
mount_options=fields[5].split(",")+fields[marker+3].split(",")
options=set(mount_options)
required={"rw","noexec","nosuid","nodev"}
sizes=[item for item in options if item.startswith("size=")]
safe_flags={item for item in options if item in {"rw","ro","noexec","exec","nosuid","suid","nodev","dev"}}
safe_flags.update("mode=1777" if item=="mode=1777" else "mode=other" for item in options if item.startswith("mode="))
observed_flags=sorted(safe_flags)
if len(sizes)!=1:
 fail("size_option","exactly_one_size_option",{"tmp_mount_count":1,"filesystem_types":["tmpfs"],
      "observed_flags":observed_flags,"size_option_count":len(sizes),"size_bytes":None})
m=re.fullmatch(r"size=([0-9]{1,10})([kmg]?)",sizes[0])
if not m:
 fail("size_format","bounded_size_syntax",{"tmp_mount_count":1,"filesystem_types":["tmpfs"],
      "observed_flags":observed_flags,"size_option_count":1,"size_bytes":None})
size=int(m.group(1))*1024**{"":0,"k":1,"m":2,"g":3}[m.group(2)]
mode_options=[item for item in mount_options if item.startswith("mode=")]
if mode_options and (len(mode_options)!=1 or mode_options[0]!="mode=1777"):
 fail("mount_flags","compatible_explicit_mode",{"tmp_mount_count":1,"filesystem_types":["tmpfs"],
      "observed_flags":observed_flags,"size_option_count":len(sizes),"size_bytes":None})
if not required<=options:
 fail("mount_flags","required_tmpfs_flags",{"tmp_mount_count":1,"filesystem_types":["tmpfs"],
      "observed_flags":observed_flags,"size_option_count":1,"size_bytes":size})
if size!=expected[role]:
 fail("mount_size","exact_role_size",{"tmp_mount_count":1,"filesystem_types":["tmpfs"],
      "observed_flags":observed_flags,"size_option_count":1,"size_bytes":size})
print(json.dumps({"status":"passed","role":role,"size_bytes":size,
                  "flags":sorted(required|{"mode=1777"}),
                  "tmp_directory_uid":tmp_stat.st_uid,"tmp_directory_gid":tmp_stat.st_gid,
                  "tmp_directory_mode":tmp_mode},separators=(",",":")))
'''


def packet_route_readback(raw_routes: Any, *, role: str,
                          interfaces: dict[str, str]) -> tuple[list[tuple[str, str | None, str]], dict[str, Any]]:
    """Return normalized IPv4 route identities and bounded, value-safe evidence."""
    if (role not in {"router", "client", "endpoint"} or not isinstance(raw_routes, list)
            or len(raw_routes) > 256 or not interfaces):
        raise NotRun("packet role route inventory has an invalid bounded shape")
    rows: list[tuple[str, str | None, str]] = []
    evidence: list[dict[str, Any]] = []
    invalid = "<invalid>"
    address_token = re.compile(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:/[0-9]{1,2})?$")
    for route in raw_routes:
        if not isinstance(route, dict):
            raise NotRun("packet role route inventory contains an invalid entry")
        raw_destination = route.get("dst", "default")
        destination: str
        safe_raw_destination: str
        if raw_destination == "default":
            destination = safe_raw_destination = "default"
        elif isinstance(raw_destination, str) and address_token.fullmatch(raw_destination):
            try:
                network = ipaddress.ip_network(raw_destination, strict=True)
                if not isinstance(network, ipaddress.IPv4Network):
                    raise ValueError("not IPv4")
                destination = network.with_prefixlen
                safe_raw_destination = raw_destination
            except ValueError:
                destination = safe_raw_destination = invalid
        else:
            destination = safe_raw_destination = invalid

        raw_gateway = route.get("gateway")
        gateway: str | None
        safe_raw_gateway: str | None
        if raw_gateway is None:
            gateway = safe_raw_gateway = None
        elif isinstance(raw_gateway, str) and address_token.fullmatch(raw_gateway) and "/" not in raw_gateway:
            try:
                gateway = safe_raw_gateway = str(ipaddress.IPv4Address(raw_gateway))
            except ValueError:
                gateway = safe_raw_gateway = invalid
        else:
            gateway = safe_raw_gateway = invalid

        raw_dev = route.get("dev")
        dev = (raw_dev if isinstance(raw_dev, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", raw_dev)
               and raw_dev in set(interfaces.values()) else invalid)
        route_type = route.get("type", "unicast")
        if route_type != "unicast":
            destination = invalid
        rows.append((destination, gateway, dev))
        if len(evidence) < 8:
            evidence.append({"destination": destination, "destination_token": safe_raw_destination,
                             "gateway": gateway, "gateway_token": safe_raw_gateway, "dev": dev,
                             "route_type": "unicast" if route_type == "unicast" else "invalid"})
    evidence.sort(key=lambda row: (row["destination"], row["gateway"] or "", row["dev"],
                                   row["destination_token"], row["gateway_token"] or ""))
    return rows, {"route_count": len(raw_routes), "routes_truncated": len(raw_routes) > 8,
                  "routes": evidence}


def validate_packet_route_inventory(raw_routes: Any, *, role: str,
                                    expected: list[tuple[str, str | None, str]],
                                    interfaces: dict[str, str]) -> tuple[list[tuple[str, str | None, str]], dict[str, Any]]:
    observed, evidence = packet_route_readback(raw_routes, role=role, interfaces=interfaces)
    route_key = lambda row: (row[0], row[1] or "", row[2])
    if sorted(observed, key=route_key) != sorted(expected, key=route_key):
        diagnostic = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        raise NotRun(f"{role} packet namespace routes differ from fixed topology; observed={diagnostic}")
    return observed, evidence


def packet_namespace_setup(docker: str, container_ids: dict[str, str], *,
                           cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    """Assign only the reviewed per-container routes and endpoint VIP."""
    expected_addresses = {
        "router": {"10.240.0.1": "lan", "198.18.240.1": "wan"},
        "client": {"10.240.0.2": "lan"},
        "endpoint": {"198.18.240.2": "wan"},
    }
    interfaces: dict[str, dict[str, str]] = {}
    for role, wanted in expected_addresses.items():
        raw = _packet_container_json(docker, container_ids[role], ["ip", "-j", "-4", "address", "show"],
                                     cwd=cwd, env=env)
        if not isinstance(raw, list):
            raise NotRun("packet role address inventory has an invalid shape")
        observed: dict[str, str] = {}
        for interface in raw:
            if not isinstance(interface, dict) or not isinstance(interface.get("addr_info"), list):
                raise NotRun("packet role address inventory contains an invalid interface")
            for item in interface["addr_info"]:
                if isinstance(item, dict) and isinstance(item.get("local"), str):
                    address = item["local"]
                    if address in wanted:
                        name = interface.get("ifname")
                        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", name)
                                or address in observed):
                            raise NotRun("packet role interface identity is ambiguous")
                        observed[address] = name
        if set(observed) != set(wanted):
            raise NotRun("packet role addresses do not match their fixed network assignments")
        interfaces[role] = {network: observed[address] for address, network in wanted.items()}

    expected_initial_subnets = {spec["subnet"] for spec in PACKET_NETWORKS.values()}
    for role, container_id in container_ids.items():
        raw = _packet_container_json(docker, container_id, ["ip", "-j", "-4", "route", "show", "table", "main"],
                                     cwd=cwd, env=env)
        if not isinstance(raw, list):
            raise NotRun("packet role route inventory has an invalid shape")
        defaults = []
        for route in raw:
            if not isinstance(route, dict):
                raise NotRun("packet role route inventory contains an invalid entry")
            destination = route.get("dst", "default")
            if destination == "default":
                defaults.append(route)
                gateway = route.get("gateway")
                if gateway not in {spec["gateway"] for spec in PACKET_NETWORKS.values()}:
                    raise NotRun("packet role inherited a default route outside its fixed Docker gateway")
            elif destination not in expected_initial_subnets:
                raise NotRun("packet role inherited an unexpected route before namespace setup")
        if len(defaults) > 1:
            raise NotRun("packet role has multiple inherited default routes")
        if defaults:
            _packet_container_command(docker, container_id, ["ip", "-4", "route", "del", "default"],
                                       cwd=cwd, env=env)

    router_if = interfaces["router"]["wan"]
    ifname = lambda role, network: interfaces[role][network]
    _packet_container_command(docker, container_ids["client"],
                              ["ip", "-4", "route", "replace", "default", "via", "10.240.0.1",
                               "dev", ifname("client", "lan")], cwd=cwd, env=env)
    _packet_container_command(docker, container_ids["endpoint"],
                              ["ip", "-4", "route", "replace", "10.240.0.0/29", "via", "198.18.240.1",
                               "dev", ifname("endpoint", "wan")], cwd=cwd, env=env)
    endpoint_addresses = _packet_container_json(docker, container_ids["endpoint"],
        ["ip", "-j", "-4", "address", "show", "dev", "lo"], cwd=cwd, env=env)
    if any(item.get("local") in {"203.0.113.53", "10.250.240.2", "1.1.1.1", "198.51.100.77"}
           for row in endpoint_addresses if isinstance(row, dict)
           for item in row.get("addr_info", []) if isinstance(item, dict)):
        raise NotRun("packet endpoint service address was already present before owned setup")
    _packet_container_command(docker, container_ids["endpoint"],
                              ["ip", "-4", "address", "add", PACKET_VIP, "dev", "lo"],
                              cwd=cwd, env=env)
    _packet_container_command(docker, container_ids["endpoint"],
                              ["ip", "-4", "address", "add", PACKET_PROTECTED_VIP, "dev", "lo"],
                              cwd=cwd, env=env)
    _packet_container_command(docker, container_ids["endpoint"],
                              ["ip", "-4", "address", "add", PACKET_DNS_UPSTREAM, "dev", "lo"],
                              cwd=cwd, env=env)
    _packet_container_command(docker, container_ids["endpoint"],
                              ["ip", "-4", "address", "add", PACKET_DNS_VPN_VIP, "dev", "lo"],
                              cwd=cwd, env=env)
    endpoint_loopback = _packet_container_json(docker, container_ids["endpoint"],
        ["ip", "-j", "-4", "address", "show", "dev", "lo"], cwd=cwd, env=env)
    endpoint_locals = [item.get("local") for row in endpoint_loopback if isinstance(row, dict)
                       for item in row.get("addr_info", []) if isinstance(item, dict)]
    if any(endpoint_locals.count(address) != 1 for address in
           ("203.0.113.53", "10.250.240.2", "1.1.1.1", "198.51.100.77")):
        raise NotRun("packet endpoint service VIP readback differs from the owned loopback aliases")
    for destination in (PACKET_VIP, PACKET_PROTECTED_VIP, PACKET_DNS_UPSTREAM, PACKET_DNS_VPN_VIP):
        _packet_container_command(docker, container_ids["router"],
                                  ["ip", "-4", "route", "replace", destination, "via", "198.18.240.2",
                                   "dev", router_if], cwd=cwd, env=env)

    expected_final = {
        "router": [("10.240.0.0/29", None, ifname("router", "lan")),
                   ("198.18.240.0/29", None, ifname("router", "wan")),
                   ("203.0.113.53/32", "198.18.240.2", ifname("router", "wan")),
                   ("10.250.240.2/32", "198.18.240.2", ifname("router", "wan")),
                   ("1.1.1.1/32", "198.18.240.2", ifname("router", "wan")),
                   ("198.51.100.77/32", "198.18.240.2", ifname("router", "wan"))],
        "client": [("10.240.0.0/29", None, ifname("client", "lan")),
                   ("default", "10.240.0.1", ifname("client", "lan"))],
        "endpoint": [("198.18.240.0/29", None, ifname("endpoint", "wan")),
                     ("10.240.0.0/29", "198.18.240.1", ifname("endpoint", "wan"))],
    }
    summaries: dict[str, Any] = {}
    for role, container_id in container_ids.items():
        raw_routes = _packet_container_json(docker, container_id,
            ["ip", "-j", "-4", "route", "show", "table", "main"], cwd=cwd, env=env)
        expected = expected_final[role]
        observed, route_evidence = validate_packet_route_inventory(
            raw_routes, role=role, expected=expected, interfaces=interfaces[role])
        summaries[role] = {"routes": sorted([{"destination": dst, "gateway": gateway, "dev": dev}
                                                for dst, gateway, dev in observed],
                                             key=lambda item: (item["destination"], item["gateway"] or "", item["dev"])),
                           "route_readback": route_evidence,
                           "interfaces": dict(sorted(interfaces[role].items()))}
    summaries["endpoint"]["service_vip"] = "203.0.113.53/32 on lo"
    summaries["endpoint"]["protected_vip"] = "10.250.240.2/32 on lo"
    summaries["endpoint"]["dns_upstream_vip"] = "1.1.1.1/32 on lo"
    summaries["endpoint"]["dns_vpn_service_vip"] = "198.51.100.77/32 on lo"
    return {"schema": "fwrouter-packet-topology/v1", "roles": summaries,
            "ipv4_forwarding": "enabled in router namespace"}


def packet_capture_start_code() -> str:
    return r'''import json, os, pathlib, re, selectors, signal, stat, subprocess, sys, time
root=pathlib.Path("/tmp/fwrouter-packet-evidence")
worker=pathlib.Path("/workspace/tests/acceptance/packet_capture_worker.py")
profile=pathlib.Path("/run/fwrouter-acceptance/profile.json")
iface=sys.argv[1] if len(sys.argv)==2 else ""
worker_sha=""
process=None
ready=None
worker_stderr=""
read_fd=write_fd=None
stage="evidence_root"
def write_metadata(value):
    target=root/"capture-process.json"
    temp=root/".capture-process.json.tmp"
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"w",encoding="ascii") as stream:
        json.dump(value,stream,sort_keys=True,separators=(",",":")); stream.write("\n")
        stream.flush(); os.fsync(stream.fileno())
    os.replace(temp,target)
try:
    info=root.lstat()
    if root.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o700:
        raise RuntimeError("evidence_root_invalid")
    if not iface or len(iface)>15 or any(not (c.isalnum() or c in "_.-") for c in iface):
        raise RuntimeError("interface_invalid")
    if worker.is_symlink() or not worker.is_file() or worker.stat().st_size>65536:
        raise RuntimeError("worker_source_invalid")
    import hashlib
    worker_sha=hashlib.sha256(worker.read_bytes()).hexdigest()
    if profile.is_symlink() or not profile.is_file() or profile.stat().st_size>65536:
        raise RuntimeError("profile_invalid")
    pdata=json.loads(profile.read_text(encoding="utf-8"))
    capture=pdata.get("packet_capture",{})
    if capture.get("capture_worker_sha256")!=worker_sha:
        raise RuntimeError("worker_profile_digest_mismatch")
    if any((root/name).exists() or (root/name).is_symlink() for name in
           ("tcp.pcap","udp.pcap","capture-status.json","capture-process.json",".capture-process.json.tmp")):
        raise RuntimeError("capture_paths_already_exist")
    stage="worker_pipe"
    read_fd,write_fd=os.pipe2(os.O_CLOEXEC|os.O_NONBLOCK)
    stage="worker_spawn"
    command=[sys.executable,str(worker),iface,str(write_fd)]
    process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,
                             close_fds=True,pass_fds=(write_fd,),start_new_session=True,cwd=str(root),
                             env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8","TZ":"UTC"})
    os.close(write_fd); write_fd=None
    stage="worker_readiness"
    stderr_fd=process.stderr.fileno(); os.set_blocking(stderr_fd,False)
    selector=selectors.DefaultSelector(); selector.register(read_fd,selectors.EVENT_READ,"ready")
    selector.register(stderr_fd,selectors.EVENT_READ,"stderr")
    deadline=time.monotonic()+10.0; raw=b""; stderr_bytes=bytearray(); stderr_total=0
    while not raw:
        if time.monotonic()>=deadline: raise RuntimeError("worker_readiness_timeout")
        events=selector.select(max(0.0,deadline-time.monotonic()))
        if not events: raise RuntimeError("worker_readiness_timeout")
        for key,_ in events:
            if key.data=="ready": raw=os.read(read_fd,4097)
            else:
                try: block=os.read(stderr_fd,4096)
                except BlockingIOError: continue
                if not block:
                    selector.unregister(stderr_fd)
                else:
                    stderr_total+=len(block)
                    if len(stderr_bytes)<2048: stderr_bytes.extend(block[:2048-len(stderr_bytes)])
        if process.poll() is not None and not raw: raise RuntimeError("worker_exited_before_readiness")
    selector.close()
    worker_stderr=stderr_bytes.decode("utf-8","replace")
    worker_stderr=re.sub(r"(?i)(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]+",r"\1[REDACTED]",worker_stderr)
    worker_stderr=re.sub(r"(?i)(password|passwd|secret|token|authorization|api[_-]?key)\s*[:=]\s*[^\s,;]+",r"\1=[REDACTED]",worker_stderr)
    worker_stderr=re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}\b","[UUID]",worker_stderr)
    worker_stderr=re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b","[EMAIL]",worker_stderr)
    worker_stderr=worker_stderr[:1024]
    process.stderr.close()
    if len(raw)>4096 or not raw.endswith(b"\n"):
        raise RuntimeError("worker_readiness_record_invalid")
    ready=json.loads(raw.decode("ascii"))
    if not isinstance(ready,dict) or ready.get("status")!="ready":
        raise RuntimeError("worker_startup_failed:"+str(ready.get("stage","unknown"))[:64])
    expected_flows={"tcp":{"snaplen":54,"filter":"(tcp and dst host 203.0.113.53 and dst port 9080) or (tcp and dst host 198.51.100.77 and dst port 9080) or (tcp and dst host 10.250.240.2 and dst port 9080) or (tcp and dst host 198.18.240.2 and (dst port 5301 or dst port 5302 or dst port 5303)) or (tcp and dst host 1.1.1.1 and dst port 53)"},
                    "udp":{"snaplen":42,"filter":"(udp and dst host 203.0.113.53 and (dst port 9081 or dst port 5353)) or (udp and dst host 198.51.100.77 and dst port 9081) or (udp and dst host 10.250.240.2 and dst port 9081) or (udp and dst host 1.1.1.1 and dst port 53)"}}
    api_version=ready.get("libpcap_api_version","")
    api_prefix="libpcap version 1.10.3"
    if (ready.get("interface")!=iface or ready.get("worker_sha256")!=worker_sha
        or ready.get("libpcap_package_version")!="1.10.3-1"
        or not isinstance(api_version,str) or not api_version.startswith(api_prefix)
        or (len(api_version)>len(api_prefix) and not api_version[len(api_prefix)].isspace())
        or not isinstance(ready.get("libpcap_library_sha256"),str)
        or len(ready["libpcap_library_sha256"])!=64
        or any(c not in "0123456789abcdef" for c in ready["libpcap_library_sha256"])
        or ready.get("direction")!="out" or ready.get("promiscuous") is not False
        or set(ready.get("flows",{}))!={"tcp","udp"}):
        raise RuntimeError("worker_readiness_contract_mismatch")
    for name,expected in expected_flows.items():
        row=ready["flows"][name]
        if (row.get("filter")!=expected["filter"] or row.get("snaplen")!=expected["snaplen"]
            or row.get("linktype")!=1 or row.get("packet_limit")!=''' + str(PACKET_CAPTURE_LIMIT) + r'''
            or row.get("header",{}).get("snaplen")!=expected["snaplen"]
            or row.get("header",{}).get("linktype")!=1
            or row.get("header",{}).get("major")!=2 or row.get("header",{}).get("minor")!=4):
            raise RuntimeError("worker_capture_shape_mismatch")
    if (type(ready.get("pid")) is not int or ready["pid"]!=process.pid
        or type(ready.get("start_ticks")) is not int or ready.get("argv")!=command):
        raise RuntimeError("worker_process_identity_mismatch")
    try:
        stat_fields=pathlib.Path(f"/proc/{process.pid}/stat").read_text(encoding="ascii")
        current_ticks=int(stat_fields[stat_fields.rfind(")")+2:].split()[19])
        if current_ticks!=ready["start_ticks"] or os.readlink(f"/proc/{process.pid}/exe")!=str(pathlib.Path(sys.executable).resolve()):
            raise RuntimeError("worker_live_identity_mismatch")
    except OSError as exc:
        raise RuntimeError("worker_live_identity_unavailable") from exc
    write_metadata({"schema":"fwrouter-packet-capture-process/v2","worker_sha256":worker_sha,
                    "interface":iface,"command":command,"ready":ready})
    print(json.dumps({"status":"started","worker_pid":process.pid,"worker_start_ticks":ready["start_ticks"],
                      "worker_sha256":worker_sha,"libpcap_package_version":ready["libpcap_package_version"],
                      "libpcap_api_version":ready["libpcap_api_version"],
                      "libpcap_library_sha256":ready["libpcap_library_sha256"],
                      "tcp_snaplen":54,"udp_snaplen":42,"packet_limit_per_capture":''' + str(PACKET_CAPTURE_LIMIT) + r'''},sort_keys=True,separators=(",",":")))
except Exception as exc:
    if process is not None and process.poll() is None:
        try: process.send_signal(signal.SIGINT)
        except OSError: pass
        try: process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            try: process.wait(timeout=2)
            except subprocess.SubprocessError: pass
    worker_error=None
    if isinstance(ready,dict) and ready.get("status")=="failed":
        error=ready.get("error")
        if isinstance(error,dict):
            worker_error={"stage":str(error.get("stage",""))[:64],
                          "exception_type":str(error.get("exception_type",""))[:64],
                          "message":str(error.get("message",""))[:256]}
    detail={"status":"failed","stage":stage,"exception_type":type(exc).__name__[:64],
            "worker_error":worker_error,"worker_stderr":worker_stderr,"worker_stderr_bytes_seen":stderr_total if "stderr_total" in locals() else 0,
            "worker_exit_code":None if process is None else process.poll()}
    if process is not None and process.poll() is not None:
        try: process.wait(timeout=0)
        except subprocess.SubprocessError: pass
    try:
        if root.is_dir() and not root.is_symlink() and stat.S_IMODE(root.stat().st_mode)==0o700:
            write_metadata(detail)
    except Exception: pass
    print(json.dumps(detail,sort_keys=True,separators=(",",":")))
    raise SystemExit(2)
finally:
    for fd in (read_fd,write_fd):
        if fd is not None:
            try: os.close(fd)
            except OSError: pass
'''


def packet_capture_stop_code() -> str:
    return r'''import json, os, pathlib, selectors, signal, stat
root=pathlib.Path("/tmp/fwrouter-packet-evidence")
meta=root/"capture-process.json"
status_path=root/"capture-status.json"
worker=pathlib.Path("/workspace/tests/acceptance/packet_capture_worker.py")
def read_json(path,limit):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o077 or info.st_size>limit:
            raise SystemExit("capture receipt file is unsafe or oversized")
        raw=os.read(fd,limit+1)
        if len(raw)>limit: raise SystemExit("capture receipt exceeds its bound")
        return json.loads(raw.decode("ascii"))
    finally: os.close(fd)
if root.is_symlink() or not root.is_dir() or stat.S_IMODE(root.stat().st_mode)!=0o700:
    raise SystemExit("owned packet evidence directory is invalid")
value=read_json(meta,8192)
if set(value)!={"schema","worker_sha256","interface","command","ready"} or value.get("schema")!="fwrouter-packet-capture-process/v2":
    raise SystemExit("owned packet capture metadata is invalid")
if worker.is_symlink() or not worker.is_file(): raise SystemExit("capture worker source is unavailable")
import hashlib
worker_sha=hashlib.sha256(worker.read_bytes()).hexdigest()
ready=value["ready"]; command=value["command"]; pid=ready.get("pid")
if (worker_sha!=value["worker_sha256"] or ready.get("worker_sha256")!=worker_sha
    or not isinstance(command,list) or len(command)!=4 or command[1]!=str(worker)
    or command[2]!=value["interface"] or ready.get("argv")!=command
    or type(pid) is not int or pid<=1 or type(ready.get("start_ticks")) is not int):
    raise SystemExit("capture worker identity metadata does not match source")
result="already_exited"
try: pidfd=os.pidfd_open(pid,0)
except ProcessLookupError: pidfd=None
if pidfd is not None:
    try:
        if os.readlink(f"/proc/{pid}/exe")!=str(pathlib.Path(command[0]).resolve()):
            raise SystemExit("capture worker executable identity changed")
        raw=pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        if int(raw[raw.rfind(")")+2:].split()[19])!=ready["start_ticks"]:
            raise SystemExit("capture worker process identity changed")
        argv=pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        if argv!=[os.fsencode(part) for part in command]: raise SystemExit("capture worker argv changed")
        signal.pidfd_send_signal(pidfd,signal.SIGINT)
        poller=selectors.DefaultSelector(); poller.register(pidfd,selectors.EVENT_READ)
        if not poller.select(5.0): raise SystemExit("capture worker did not stop after SIGINT")
        poller.close(); result="stopped"
    finally: os.close(pidfd)
final=read_json(status_path,4096)
if (final.get("status")!="stopped" or final.get("exit_code")!=0 or final.get("pid")!=pid
    or final.get("start_ticks")!=ready["start_ticks"] or final.get("interface")!=value["interface"]
    or final.get("libpcap_package_version")!="1.10.3-1"
    or final.get("libpcap_api_version")!=ready.get("libpcap_api_version")
    or final.get("libpcap_library_sha256")!=ready.get("libpcap_library_sha256")
    or set(final.get("flows",{}))!={"tcp","udp"}):
    raise SystemExit("capture worker final status is incomplete or failed")
files={}
for name,snaplen in (("tcp",54),("udp",42)):
    row=final["flows"][name]; path=root/(name+".pcap"); info=path.lstat()
    expected_filter=("(tcp and dst host 203.0.113.53 and dst port 9080) or (tcp and dst host 198.51.100.77 and dst port 9080) or (tcp and dst host 10.250.240.2 and dst port 9080) or (tcp and dst host 198.18.240.2 and (dst port 5301 or dst port 5302 or dst port 5303)) or (tcp and dst host 1.1.1.1 and dst port 53)"
                if name=="tcp" else "(udp and dst host 203.0.113.53 and (dst port 9081 or dst port 5353)) or (udp and dst host 198.51.100.77 and dst port 9081) or (udp and dst host 10.250.240.2 and dst port 9081) or (udp and dst host 1.1.1.1 and dst port 53)")
    if (type(row.get("count")) is not int or not 0<=row["count"]<=''' + str(PACKET_CAPTURE_LIMIT) + r''' or row.get("snaplen")!=snaplen
        or row.get("filter")!=expected_filter or row.get("header",{}).get("major")!=2
        or row.get("header",{}).get("minor")!=4 or row.get("header",{}).get("linktype")!=1
        or path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o077
        or not 24<=info.st_size<=24+''' + str(PACKET_CAPTURE_LIMIT) + r'''*(16+snaplen)):
        raise SystemExit("owned bounded capture file or final count is invalid")
    files[name]={"bytes":info.st_size,"packets":row["count"],"snaplen":snaplen}
print(json.dumps({"status":"stopped","worker_status":result,"worker_pid":pid,
                  "worker_start_ticks":ready["start_ticks"],"worker_sha256":worker_sha,
                  "libpcap_package_version":final["libpcap_package_version"],
                  "libpcap_api_version":final["libpcap_api_version"],
                  "libpcap_library_sha256":final["libpcap_library_sha256"],"files":files},
                 sort_keys=True,separators=(",",":")))
'''


def validate_packet_capture(path: Path, *, protocol: int, snaplen: int,
                            allowed_destinations: dict[tuple[str, str, int], set[int]]) -> dict[str, Any]:
    """Validate bounded Ethernet/IPv4 headers and reject any captured payload."""
    try:
        info = path.lstat()
        maximum = 24 + PACKET_CAPTURE_LIMIT * (16 + snaplen)
        if (path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_size < 24 or info.st_size > maximum):
            raise NotRun("packet capture file is outside its exported-owner/size/type bounds")
        raw = path.read_bytes()
    except OSError as exc:
        raise NotRun("packet capture file could not be safely read") from exc
    endian_by_magic = {b"\xd4\xc3\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">",
                       b"\x4d\x3c\xb2\xa1": "<", b"\xa1\xb2\x3c\x4d": ">"}
    endian = endian_by_magic.get(raw[:4])
    if endian is None or len(raw) < 24:
        raise NotRun("packet capture pcap header is invalid")
    major, minor, _zone, _sigfigs, observed_snaplen, linktype = struct.unpack_from(endian + "HHiiII", raw, 4)
    if (major != 2 or minor != 4 or observed_snaplen != snaplen or linktype != 1):
        raise NotRun("packet capture format differs from its fixed Ethernet profile")
    offset = 24
    counts: dict[str, int] = {}
    records = 0
    while offset < len(raw):
        if len(raw) - offset < 16:
            raise NotRun("packet capture contains a truncated record header")
        _seconds, _fraction, caplen, wirelen = struct.unpack_from(endian + "IIII", raw, offset)
        offset += 16
        if (caplen < 14 + 20 or caplen > snaplen or wirelen < caplen
                or offset + caplen > len(raw) or records >= PACKET_CAPTURE_LIMIT):
            raise NotRun("packet capture record exceeds its reviewed bounds")
        frame = raw[offset:offset + caplen]
        offset += caplen
        if frame[12:14] != b"\x08\x00":
            raise NotRun("packet capture contains a non-IPv4 Ethernet frame")
        ihl = (frame[14] & 0x0f) * 4
        if frame[14] >> 4 != 4 or ihl < 20 or caplen < 14 + ihl:
            raise NotRun("packet capture contains an invalid IPv4 header")
        total_length = struct.unpack_from("!H", frame, 16)[0]
        if total_length < ihl or frame[23] != protocol:
            raise NotRun("packet capture protocol differs from its fixed filter")
        source = socket.inet_ntoa(frame[26:30])
        destination = socket.inet_ntoa(frame[30:34])
        fragment = struct.unpack_from("!H", frame, 20)[0]
        if fragment & 0x1fff:
            raise NotRun("packet capture includes a noninitial IPv4 fragment")
        transport = 14 + ihl
        if protocol == 6:
            if caplen < transport + 20 or total_length < ihl + 20:
                raise NotRun("packet capture TCP header is incomplete")
            destination_port = struct.unpack_from("!H", frame, transport + 2)[0]
            tcp_hlen = ((frame[transport + 12] >> 4) & 0xf) * 4
            if tcp_hlen < 20 or total_length < ihl + tcp_hlen or caplen > transport + tcp_hlen:
                raise NotRun("packet capture includes TCP payload or a malformed TCP header")
        elif protocol == 17:
            if caplen < transport + 8 or total_length < ihl + 8 or caplen > transport + 8:
                raise NotRun("packet capture includes UDP payload or a malformed UDP header")
            destination_port = struct.unpack_from("!H", frame, transport + 2)[0]
        else:
            raise NotRun("packet capture validator protocol is not supported")
        ports = allowed_destinations.get((source, destination, protocol), set())
        if destination_port not in ports:
            raise NotRun("packet capture contains a source, destination, or port outside the owned fixture")
        key = f"{source}>{destination}:{destination_port}"
        counts[key] = counts.get(key, 0) + 1
        records += 1
    return {"records": records, "header_only": True, "snaplen": snaplen,
            "protocol": "tcp" if protocol == 6 else "udp", "flows": dict(sorted(counts.items())),
            "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def export_validated_packet_capture(copy_capture: Any, source: str, quarantine_path: Path,
                                    published_path: Path, *, owned_root: Path, artifact_root: Path,
                                    protocol: int, snaplen: int,
                                    allowed_destinations: dict[tuple[str, int], set[int]],
                                    receipt: dict[str, Any], name: str) -> dict[str, Any]:
    """Copy into private quarantine and publish only a header-validated capture."""

    def discard(path: Path, expected_parent: Path) -> None:
        try:
            if path.parent.resolve(strict=True) != expected_parent.resolve(strict=True):
                raise NotRun("packet capture cleanup path is outside its owned directory")
            info = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            path.unlink()
        else:
            raise NotRun("packet capture cleanup encountered a non-file path")

    try:
        owned_resolved = owned_root.resolve(strict=True)
        artifact_resolved = artifact_root.resolve(strict=True)
        if (quarantine_path.parent.resolve(strict=True) != owned_resolved
                or published_path.parent.resolve(strict=True) != artifact_resolved
                or owned_resolved == artifact_resolved
                or owned_resolved.is_relative_to(artifact_resolved)
                or artifact_resolved.is_relative_to(owned_resolved)
                or quarantine_path.exists() or quarantine_path.is_symlink()
                or published_path.exists() or published_path.is_symlink()):
            raise NotRun("packet capture paths are not fresh owned quarantine/export locations")
    except (NotRun, OSError, RuntimeError) as exc:
        cleanup_failed = False
        for path, parent in ((quarantine_path, owned_root), (published_path, artifact_root)):
            try:
                discard(path, parent)
            except (NotRun, OSError, RuntimeError):
                cleanup_failed = True
        if cleanup_failed:
            mark_cleanup_unconfirmed(receipt, "packet capture quarantine cleanup")
        mark_cleanup_unconfirmed(receipt, "packet capture export precondition")
        return {"copied": False, "published": False,
                "reason": "capture export precondition failed",
                "validation_error": str(exc)[:256]}

    copy_result: dict[str, Any] = {}
    try:
        copied = copy_capture(source, quarantine_path)
        if not isinstance(copied, dict):
            raise NotRun("packet capture copy returned an invalid result")
        copy_result = copied
        if copied.get("copied") is not True:
            discard(quarantine_path, owned_root)
            discard(published_path, artifact_root)
            mark_cleanup_unconfirmed(receipt, "packet capture copy failed")
            return {"copied": False, "published": False,
                    "exit_code": copied.get("exit_code"), "method": copied.get("method", "docker-cp"),
                    "copy_stderr": _redact_public(copied.get("stderr", ""), limit=2048),
                    "copy_fallback_stderr": _redact_public(copied.get("fallback_error", ""), limit=2048),
                    "docker_cp_failure": ({"exit_code": copied.get("docker_cp_exit_code"),
                                            "stderr": _redact_public(copied.get("docker_cp_stderr", ""), limit=2048)}
                                           if "docker_cp_exit_code" in copied else None),
                    "reason": "capture copy failed"}
        proof = validate_packet_capture(quarantine_path, protocol=protocol, snaplen=snaplen,
                                        allowed_destinations=allowed_destinations)
        os.replace(quarantine_path, published_path)
        receipt.setdefault("packet_captures", {})[name] = proof
        return {"copied": True, "published": True, "exit_code": copied.get("exit_code", 0),
                "method": copied.get("method", "docker-cp"), "proof": proof,
                "docker_cp_failure": ({"exit_code": copied.get("docker_cp_exit_code"),
                                       "stderr": _redact_public(copied.get("docker_cp_stderr", ""), limit=2048)}
                                      if "docker_cp_exit_code" in copied else None)}
    except (NotRun, OSError, ValueError) as exc:
        try:
            discard(quarantine_path, owned_root)
            discard(published_path, artifact_root)
        except (NotRun, OSError, RuntimeError):
            mark_cleanup_unconfirmed(receipt, "packet capture quarantine cleanup")
        mark_cleanup_unconfirmed(receipt, "packet capture evidence")
        return {"copied": False, "published": False,
                "exit_code": copy_result.get("exit_code"),
                "method": copy_result.get("method", "docker-cp"),
                "validation_error": str(exc)[:256]}


def packet_role_readiness_code() -> str:
    """Poll only the fixed role-control endpoints from the router namespace."""
    return r'''import json, time, urllib.error, urllib.request
targets = {"client":("http://10.240.0.2:8081/ready", lambda x: x.get("role")=="client" and x.get("ready") is True),
           "endpoint":("http://198.18.240.2:8082/ready", lambda x: x.get("role")=="endpoint" and x.get("ready") is True and isinstance(x.get("sockets"),dict) and all(x["sockets"].get(k) is True for k in ("xray_tcp_5301","xray_tcp_5302","xray_tcp_5303","tls_decoy_tcp_9443","http_tcp_9080","udp_echo_9081","dns_udp_5353","dns_upstream_udp_53","dns_upstream_tcp_53")))}
deadline=time.monotonic()+10.0; ready={}; observations={role:{"attempts":0,"last_error":"not_attempted"} for role in targets}
while time.monotonic()<deadline and len(ready)<2:
    for role,(url,valid) in targets.items():
        if role in ready: continue
        observations[role]["attempts"]+=1
        try:
            with urllib.request.urlopen(url, timeout=0.4) as response:
                observations[role]["last_http_status"]=response.status
                body=response.read(4097)
                if response.status==200 and len(body)<=4096:
                    value=json.loads(body)
                    if isinstance(value,dict) and valid(value):
                        ready[role]=True; observations[role]["last_error"]="none"
                    else: observations[role]["last_error"]="invalid_readiness"
                elif len(body)>4096: observations[role]["last_error"]="oversized_response"
                else: observations[role]["last_error"]="unexpected_http_status"
        except urllib.error.HTTPError as exc:
            observations[role]["last_http_status"]=int(exc.code)
            observations[role]["last_error"]="http_error"
        except (OSError, urllib.error.URLError) as exc:
            reason=getattr(exc,"reason",None)
            observations[role]["last_error"]=type(reason if reason is not None else exc).__name__[:64]
        except (ValueError, UnicodeError):
            observations[role]["last_error"]="invalid_json"
if set(ready)!={"client","endpoint"}:
    print(json.dumps({"status":"failed","roles":observations},sort_keys=True,separators=(",",":")))
    raise SystemExit(1)
print(json.dumps({"status":"passed","roles":observations},sort_keys=True,separators=(",",":")))
'''


def packet_fixture_supervisor_code(role: str) -> str:
    """Start one fixed fixture with bounded, owned stderr and an exit receipt."""
    if role not in {"client", "endpoint"}:
        raise NotRun("packet fixture supervisor role is invalid")
    return f'''import json, os, pathlib, signal, subprocess, sys
role={role!r}; root=pathlib.Path({PACKET_ROLE_DIAGNOSTIC_ROOT!r})
root.mkdir(mode=0o700, parents=False, exist_ok=True)
st=root.lstat()
assert root.is_dir() and not root.is_symlink() and st.st_uid==0 and st.st_mode & 0o077==0
log=root/(role+".stderr"); status=root/(role+".status.json")
flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW
fd=os.open(log,flags,0o600)
def write_status(payload):
    status_fd=os.open(status,flags,0o600)
    with os.fdopen(status_fd,"wb") as stream: stream.write(json.dumps(payload,sort_keys=True,separators=(",",":" )).encode("ascii")+b"\\n"); stream.flush(); os.fsync(stream.fileno())
try:
    child=subprocess.Popen([sys.executable,"/workspace/tests/acceptance/network_fixture.py",role],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,close_fds=True,
        start_new_session=True)
except Exception as exc:
    with os.fdopen(fd,"wb") as output: output.write(("fixture supervisor failed: "+type(exc).__name__).encode("ascii","replace")[:{PACKET_ROLE_DIAGNOSTIC_LIMIT}])
    write_status({{"role":role,"exit_code":127,"error_class":type(exc).__name__[:64]}})
    raise SystemExit(127)
def forward(signum,frame):
    if child.poll() is None: child.send_signal(signum)
signal.signal(signal.SIGTERM,forward); signal.signal(signal.SIGINT,forward)
captured=0
with os.fdopen(fd,"wb") as output:
    while True:
        block=child.stdout.read1(1024)
        if not block: break
        if captured<{PACKET_ROLE_DIAGNOSTIC_LIMIT}:
            kept=block[:{PACKET_ROLE_DIAGNOSTIC_LIMIT}-captured]
            output.write(kept); output.flush(); captured+=len(kept)
    output.flush(); os.fsync(output.fileno())
code=child.wait()
write_status({{"role":role,"exit_code":code}})
raise SystemExit(code)
'''


def packet_role_diagnostics_code(role: str) -> str:
    """Read only fixed root-owned fixture diagnostics with strict byte bounds."""
    if role not in {"client", "endpoint"}:
        raise NotRun("packet diagnostics role is invalid")
    return f'''import json, os, pathlib, stat
root=pathlib.Path({PACKET_ROLE_DIAGNOSTIC_ROOT!r}); role={role!r}
root_info=root.lstat()
assert root.is_dir() and not root.is_symlink() and root_info.st_uid==0 and root_info.st_mode&0o077==0
def read(name,limit):
    path=root/name
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o077 or info.st_size>limit:
            os.close(fd)
            return {{"state":"unsafe_or_oversized"}}
        with os.fdopen(fd,"rb") as stream: data=stream.read(limit+1)
        if len(data)>limit: return {{"state":"unsafe_or_oversized"}}
        return {{"state":"present","data":data.decode("utf-8","replace")}}
    except FileNotFoundError: return {{"state":"missing"}}
    except OSError: return {{"state":"unreadable"}}
result={{"role":role,"status":read(role+".status.json",256),"stderr":read(role+".stderr",{PACKET_ROLE_DIAGNOSTIC_LIMIT})}}
print(json.dumps(result,sort_keys=True,separators=(",",":")))
'''


def packet_router_guard_setup_code(lan_interface: str, wan_interface: str) -> str:
    """Install a separate closed packet guard after fixed router routes are verified."""
    for value in (lan_interface, wan_interface):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", value):
            raise NotRun("router guard interface is outside the fixed role contract")
    return f'''import json, subprocess
lan={lan_interface!r}; wan={wan_interface!r}; table="fwrouter_packet_guard"
counter_names={{"router_stub_drop","router_egress_drop","router_forward_drop","router_input_drop",
               "router_protected_tcp_output","router_protected_udp_output",
               "router_protected_tcp_forward","router_protected_udp_forward",
               "router_dns_tcp_output","router_dns_udp_output","router_dns_tcp_input","router_dns_udp_input",
               "router_dns_vpn_direct_output","router_dns_vpn_direct_forward",
               "router_ipv6_output_drop","router_ipv6_input_drop","router_ipv6_forward_drop"}}
rules=[
 f'add table inet {{table}}',
 *[f'add counter inet {{table}} {{name}}' for name in sorted(counter_names)],
 'add chain inet fwrouter_packet_guard output {{ type filter hook output priority -10; policy drop; }}',
 'add chain inet fwrouter_packet_guard input {{ type filter hook input priority -10; policy drop; }}',
 'add chain inet fwrouter_packet_guard forward {{ type filter hook forward priority -10; policy drop; }}',
 'add rule inet fwrouter_packet_guard output ip daddr 127.0.0.11 counter name router_stub_drop drop comment "fwrouter packet guard dns stub deny v1"',
 'add rule inet fwrouter_packet_guard output meta nfproto ipv6 oifname != "lo" counter name router_ipv6_output_drop drop comment "fwrouter packet guard ipv6 output deny v1"',
 'add rule inet fwrouter_packet_guard output oifname "lo" accept comment "fwrouter packet guard loopback allow v1"',
 'add rule inet fwrouter_packet_guard output ct state {{ established, related }} accept comment "fwrouter packet guard established output allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 10.240.0.2 tcp dport 443 accept comment "fwrouter packet guard browser tcp dport 443 v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 10.240.0.2 udp dport 8443 accept comment "fwrouter packet guard browser udp dport 8443 v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 10.240.0.2 tcp dport 8081 accept comment "fwrouter packet guard client control allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.18.240.2 tcp dport 8082 accept comment "fwrouter packet guard endpoint control allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.18.240.2 tcp dport 5301 accept comment "fwrouter packet guard vless allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.18.240.2 tcp dport 5302 accept comment "fwrouter packet guard selector vless allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.18.240.2 tcp dport 5303 accept comment "fwrouter packet guard reality allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 1.1.1.1 tcp dport 53 counter name router_dns_tcp_output accept comment "fwrouter packet guard owned dns tcp upstream allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 1.1.1.1 udp dport 53 counter name router_dns_udp_output accept comment "fwrouter packet guard owned dns udp upstream allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.51.100.77 tcp dport 9080 counter name router_dns_vpn_direct_output accept comment "fwrouter packet guard dns-selected vpn direct-route observation v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 198.51.100.77 udp dport 9081 counter name router_dns_vpn_direct_output accept comment "fwrouter packet guard dns-selected vpn direct-route observation v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 203.0.113.53 tcp dport 443 accept comment "fwrouter packet guard browser tcp dport 443 v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 203.0.113.53 udp dport 8443 accept comment "fwrouter packet guard browser udp dport 8443 v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 203.0.113.53 tcp dport 9080 accept comment "fwrouter packet guard vip tcp allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 203.0.113.53 udp dport {{ 9081, 5353 }} accept comment "fwrouter packet guard vip udp allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 10.250.240.2 tcp dport 9080 counter name router_protected_tcp_output accept comment "fwrouter packet guard protected tcp exact allow v1"',
 'add rule inet fwrouter_packet_guard output ip daddr 10.250.240.2 udp dport 9081 counter name router_protected_udp_output accept comment "fwrouter packet guard protected udp exact allow v1"',
 'add rule inet fwrouter_packet_guard output counter name router_egress_drop drop comment "fwrouter packet guard egress deny v1"',
 'add rule inet fwrouter_packet_guard input iifname "lo" accept comment "fwrouter packet guard loopback input allow v1"',
 'add rule inet fwrouter_packet_guard input meta nfproto ipv6 iifname != "lo" counter name router_ipv6_input_drop drop comment "fwrouter packet guard ipv6 input deny v1"',
 'add rule inet fwrouter_packet_guard input ct state {{ established, related }} accept comment "fwrouter packet guard established input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 tcp dport 443 accept comment "fwrouter packet guard browser tcp dport 443 v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 udp dport 8443 accept comment "fwrouter packet guard browser udp dport 8443 v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 tcp dport 9080 accept comment "fwrouter packet guard lan vip tcp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 udp dport {{{{ 9081, 5353 }}}} accept comment "fwrouter packet guard lan vip udp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 10.240.0.1 tcp dport {{{{ 5202, 5204 }}}} accept comment "fwrouter packet guard lan tproxy tcp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 10.240.0.1 udp dport {{{{ 5203, 5205 }}}} accept comment "fwrouter packet guard lan tproxy udp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 10.240.0.1 tcp dport 53 counter name router_dns_tcp_input accept comment "fwrouter packet guard lan dns tcp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 10.240.0.1 udp dport 53 counter name router_dns_udp_input accept comment "fwrouter packet guard lan dns udp input allow v1"',
 f'add rule inet fwrouter_packet_guard input iifname "{{lan}}" ip saddr 10.240.0.2 ip daddr 198.51.100.77 udp dport 9081 accept comment "fwrouter packet guard lan dns vpn vip udp input allow v1"',
 'add rule inet fwrouter_packet_guard input counter name router_input_drop drop comment "fwrouter packet guard input deny v1"',
 'add rule inet fwrouter_packet_guard forward meta nfproto ipv6 counter name router_ipv6_forward_drop drop comment "fwrouter packet guard ipv6 forward deny v1"',
 'add rule inet fwrouter_packet_guard forward ct state {{ established, related }} accept comment "fwrouter packet guard established forward allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 tcp dport 443 accept comment "fwrouter packet guard browser tcp dport 443 v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 udp dport 8443 accept comment "fwrouter packet guard browser udp dport 8443 v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 tcp dport 9080 accept comment "fwrouter packet guard lan vip tcp forward allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 203.0.113.53 udp dport {{{{ 9081, 5353 }}}} accept comment "fwrouter packet guard lan vip udp forward allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.3 ip daddr 203.0.113.53 tcp dport 9080 accept comment "fwrouter packet guard lan secondary vip tcp forward allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.3 ip daddr 203.0.113.53 udp dport 9081 accept comment "fwrouter packet guard lan secondary vip udp forward allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 198.51.100.77 tcp dport 9080 counter name router_dns_vpn_direct_forward accept comment "fwrouter packet guard dns-selected vpn direct-route observation v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 198.51.100.77 udp dport 9081 counter name router_dns_vpn_direct_forward accept comment "fwrouter packet guard dns-selected vpn direct-route observation v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 10.250.240.2 tcp dport 9080 counter name router_protected_tcp_forward accept comment "fwrouter packet guard protected tcp forward exact allow v1"',
 f'add rule inet fwrouter_packet_guard forward iifname "{{lan}}" oifname "{{wan}}" ip saddr 10.240.0.2 ip daddr 10.250.240.2 udp dport 9081 counter name router_protected_udp_forward accept comment "fwrouter packet guard protected udp forward exact allow v1"',
 'add rule inet fwrouter_packet_guard forward counter name router_forward_drop drop comment "fwrouter packet guard forward deny v1"',
]
script="\\n".join(rules)+"\\n"
present=subprocess.run(["/usr/sbin/nft","-j","list","table","inet",table],capture_output=True,timeout=5,check=False)
if present.returncode == 0: raise SystemExit("router packet guard table already exists")
if present.stdout.strip(): raise SystemExit("router packet guard preflight returned unexpected output")
checked=subprocess.run(["/usr/sbin/nft","-c","-f","-"],input=script.encode(),capture_output=True,timeout=8,check=False)
if checked.returncode: raise SystemExit("router packet guard syntax check failed")
applied=subprocess.run(["/usr/sbin/nft","-f","-"],input=script.encode(),capture_output=True,timeout=8,check=False)
if applied.returncode: raise SystemExit("router packet guard apply failed")
readback=subprocess.run(["/usr/sbin/nft","-j","list","table","inet",table],capture_output=True,timeout=8,check=False)
if readback.returncode or len(readback.stdout)>65536: raise SystemExit("router packet guard readback failed")
value=json.loads(readback.stdout); rows=value.get("nftables",[])
chains={{row["chain"]["name"]:row["chain"] for row in rows if isinstance(row,dict) and isinstance(row.get("chain"),dict)}}
expected_hooks={{"input":"input","output":"output","forward":"forward"}}
if set(chains)!=set(expected_hooks): raise SystemExit("router packet guard chain inventory differs")
for name,hook in expected_hooks.items():
    chain=chains[name]
    if chain.get("hook")!=hook or chain.get("policy")!="drop" or chain.get("prio")!=-10:
        raise SystemExit("router packet guard chain policy differs")
observed_counters={{row["counter"].get("name") for row in rows if isinstance(row,dict) and isinstance(row.get("counter"),dict)}}
if observed_counters!=counter_names: raise SystemExit("router packet guard counter inventory differs")
comments={{row["rule"].get("comment") for row in rows if isinstance(row,dict) and isinstance(row.get("rule"),dict)}}
expected_comments={{line.split('comment "',1)[1].split('"',1)[0] for line in rules if ' comment "' in line}}
if comments!=expected_comments: raise SystemExit("router packet guard rule inventory differs")
print(json.dumps({{"status":"passed","table":"inet fwrouter_packet_guard","chains":sorted(chains),
                  "counters":sorted(counter_names),"rules":len(comments),"priority":-10,
                  "dns_stub_drop_precedes_loopback_allow":True}},sort_keys=True,separators=(",",":")))
'''


def packet_capture_allowed_destinations() -> tuple[tuple[str, int, int, dict[tuple[str, str, int], set[int]]], ...]:
    """Return the exact per-protocol flow allowlists for owned packet evidence."""
    return (
        ("tcp", 6, 54, {("10.240.0.2", "203.0.113.53", 6): {9080},
                         ("10.240.0.3", "203.0.113.53", 6): {9080},
                         ("10.240.0.2", "198.51.100.77", 6): {9080},
                         ("198.18.240.1", "198.51.100.77", 6): {9080},
                         ("198.18.240.1", "198.18.240.2", 6): {5301, 5302, 5303},
                         ("10.240.0.2", "10.250.240.2", 6): {9080},
                         ("198.18.240.1", "1.1.1.1", 6): {53}}),
        ("udp", 17, 42, {("10.240.0.2", "203.0.113.53", 17): {9081, 5353},
                          ("10.240.0.3", "203.0.113.53", 17): {9081},
                          ("10.240.0.2", "198.51.100.77", 17): {9081},
                          ("198.18.240.1", "198.51.100.77", 17): {9081},
                          ("10.240.0.2", "10.250.240.2", 17): {9081},
                          ("198.18.240.1", "1.1.1.1", 17): {53}}),
    )


def _docker_json(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 30,
                 stage: str | None = None) -> Any:
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if stage is not None:
            raise NotRun(f"{stage} could not complete: {type(exc).__name__}") from exc
        raise NotRun(f"bounded container-control command failed: {argv[0]} {argv[1] if len(argv) > 1 else ''}") from exc
    if proc.returncode:
        if stage is not None:
            stderr = _redact_public(proc.stderr, limit=2048).strip()
            raise NotRun(f"{stage} failed exit_code={proc.returncode} stderr={stderr or '[empty]'}")
        raise NotRun(f"container-control command failed or exceeded output bound: {argv[0]}")
    if len(proc.stdout) > MAX_RECEIPT_BYTES:
        if stage is not None:
            raise NotRun(f"{stage} returned output above the fixed bound")
        raise NotRun(f"container-control command failed or exceeded output bound: {argv[0]}")
    try:
        return json.loads(proc.stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NotRun(f"container-control command returned invalid JSON: {argv[0]}") from exc


def _docker_text(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 30) -> str:
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("bounded container-control command failed") from exc
    if proc.returncode or len(proc.stdout) > 4096:
        raise NotRun("container identity command failed or exceeded its bound")
    return proc.stdout.decode("utf-8", "strict").strip()


def compose_service_lookup_argv(docker: str, compose_args: list[str], project: str,
                                service_name: str) -> list[str]:
    """Build the closed Compose service lookup, including stopped containers."""
    if service_name not in {"application", "lanclient", "endpoint"}:
        raise NotRun("Compose service lookup is outside the exact acceptance role set")
    return [docker, "compose", *compose_args, "-p", project, "ps", "--all", "-q", service_name]


def _run_acceptance_tests(argv: list[str], *, cwd: Path, env: dict[str, str], output_path: Path) -> tuple[int, str, float]:
    import resource

    started = time.monotonic()
    with output_path.open("wb") as stream:
        child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                 start_new_session=True, preexec_fn=lambda: resource.setrlimit(
                                     resource.RLIMIT_FSIZE, (MAX_TEST_OUTPUT_BYTES, MAX_TEST_OUTPUT_BYTES)))
        try:
            code = child.wait(timeout=MAX_TEST_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, 9)
            child.wait(timeout=5)
            code = 124
    content = _redact_public(output_path.read_bytes()[:MAX_TEST_OUTPUT_BYTES], limit=MAX_TEST_OUTPUT_BYTES)
    output_path.write_text(content, encoding="utf-8")
    return code, content, round(time.monotonic() - started, 3)


def expected_acceptance_nodeids(suite: str) -> set[str]:
    """Reviewable source registry, checked without importing application tests."""
    if suite in _KERNEL_SUITES:
        return set()
    if suite == "functional":
        raise NotRun("'functional' is ambiguous; select functional-ordinary, provider-cohort, or the full profile bundle")
    if suite not in {"functional-ordinary", "recovery", *_DIAGNOSTIC_SUITES}:
        raise NotRun("unknown acceptance suite")
    import importlib.util
    path = ROOT / "tests/acceptance/source_catalog.py"
    spec = importlib.util.spec_from_file_location("fwrouter_acceptance_source_catalog", path)
    if spec is None or spec.loader is None:
        raise NotRun("acceptance source catalog is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        rows = module.read_catalog(ROOT)
    except (OSError, ValueError, SyntaxError) as exc:
        raise NotRun(f"acceptance source registry is incomplete or stale: {exc}") from exc
    if suite in _DIAGNOSTIC_SUITES:
        if suite in _DIAGNOSTIC_NODEIDS:
            diagnostics = {_DIAGNOSTIC_NODEIDS[suite]}
        elif suite == "provider-cohort":
            diagnostics = set(_PROVIDER_COHORT_NODEIDS)
        elif suite == "fence-diagnostic":
            diagnostics = set(_FENCE_DIAGNOSTIC_NODEIDS)
        elif suite == "target-diagnostic":
            diagnostics = set(_TARGET_DIAGNOSTIC_NODEIDS)
        elif suite in {"recovery-diagnostic", _KERNEL_RECOVERY_SUITE}:
            diagnostics = set(_RECOVERY_DIAGNOSTIC_NODEIDS)
        elif suite == "reentry-diagnostic":
            diagnostics = set(_REENTRY_DIAGNOSTIC_NODEIDS)
        elif suite == _PACKET_DIAGNOSTIC_SUITE:
            diagnostics = set(_PACKET_DIAGNOSTIC_NODEIDS)
        elif suite == _RUNTIME_SCALE_DIAGNOSTIC_SUITE:
            diagnostics = set(_RUNTIME_SCALE_DIAGNOSTIC_NODEIDS)
        elif suite == _IDENTITY_DIAGNOSTIC_SUITE:
            diagnostics = set(_IDENTITY_DIAGNOSTIC_NODEIDS)
        elif suite == _FINAL_REGRESSIONS_DIAGNOSTIC_SUITE:
            diagnostics = set(_FINAL_REGRESSIONS_DIAGNOSTIC_NODEIDS)
        else:
            raise NotRun("diagnostic suite has no fixed node set")
        expected_catalog_suite = "packet" if suite in {
            _PACKET_DIAGNOSTIC_SUITE, _RUNTIME_SCALE_DIAGNOSTIC_SUITE
        } else "functional"
        if not diagnostics.issubset({row["nodeid"] for row in rows if row["suite"] == expected_catalog_suite}):
            raise NotRun("fixed diagnostic node set is absent from its exact source catalog suite")
        return diagnostics
    selected = {row["nodeid"] for row in rows if row["suite"] == suite}
    if suite == "functional-ordinary":
        functional = {row["nodeid"] for row in rows if row["suite"] == "functional"}
        packet = {row["nodeid"] for row in rows if row["suite"] == "packet"}
        provider = set(_PROVIDER_COHORT_NODEIDS)
        if (len(functional) != 42 or len(packet) != 4 or len(provider) != 12
                or not provider <= functional or functional & packet):
            raise NotRun("functional profile partitions differ from the reviewed 42+4 inventory")
        selected = functional - provider
        if len(selected) != 30 or selected & provider or selected | provider != functional:
            raise NotRun("ordinary/provider profile partitions are not disjoint and exhaustive")
    if not selected:
        raise NotRun("acceptance suite has no registered scenarios")
    return selected


def validate_suite_node_receipt(rows: Any, suite: str, junit_nodeids: list[str]) -> None:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise NotRun("application suite receipt contains an invalid node list")
    nodeids = [row.get("nodeid") for row in rows]
    expected = expected_acceptance_nodeids(suite)
    if (len(nodeids) != len(set(nodeids)) or set(nodeids) != expected
            or set(nodeids) != set(junit_nodeids) or len(junit_nodeids) != len(set(junit_nodeids))):
        raise NotRun("application suite receipt node IDs do not match JUnit and suite selection")
    for row in rows:
        phases = row.get("phases")
        if (not isinstance(phases, dict)
                or set(phases) != {"setup", "call", "teardown"}
                or any(value not in {"passed", "failed", "skipped"} for value in phases.values())
                or row.get("status") not in {"passed", "failed", "skipped"}):
            raise NotRun("application receipt includes an incomplete test phase")
        if suite in _DIAGNOSTIC_SUITES and row["status"] == "skipped":
            raise NotRun("diagnostic receipt skipped a selected scenario")
        if suite not in _DIAGNOSTIC_SUITES and (row["status"] != "passed" or any(v != "passed" for v in phases.values())):
            raise NotRun("application receipt includes a skipped or failed required phase")


def validate_application_receipt_scope(receipt: Any, profile: Any) -> None:
    if not isinstance(receipt, dict) or not isinstance(profile, dict):
        raise NotRun("application receipt/profile scope is invalid")
    expected = profile.get("profile")
    if expected not in {"hosted-native-process", "hosted-kernel-dataplane", "hosted-kernel-packet"}:
        raise NotRun("selected profile is not an application-test profile")
    if receipt.get("scope") != expected:
        raise NotRun("application receipt scope does not match the selected profile")


_BROWSER_RESOURCE_CASES = {
    "test_real_chromium_navigation_locale_and_settings_write": "navigation",
    "test_real_chromium_provider_exclusive_control_persists_and_excludes_auto_candidate": "provider_exclusive",
    "test_real_chromium_provider_controls_report_real_api_failure_without_success": "provider_error",
    "test_real_chromium_xray_client_editor_uses_api_jobs_and_native_readback": "xray_client_editor",
}


def _browser_resource_diagnostic(case: ET.Element, nodeid: str) -> dict[str, Any] | None:
    """Retain only the existing bounded numeric browser samples, never raw JUnit."""
    module, _, name = nodeid.partition("::")
    scenario = _BROWSER_RESOURCE_CASES.get(name)
    if module != "tests/application_acceptance/test_browser_locale.py" or scenario is None:
        return None
    properties = [row for row in case.findall("properties/property")
                  if row.get("name") == f"browser_resource_diagnostic_{scenario}"]
    if len(properties) != 1:
        return None
    encoded = properties[0].get("value", "")
    if len(encoded.encode("utf-8")) > 4096:
        return None
    try:
        value = json.loads(encoded)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("scenario") != scenario
            or value.get("launch_outcome") not in ("not_started", "failed", "succeeded")):
        return None
    samples = value.get("samples")
    phases = ("before_launch", "after_launch", "posttest")
    if not isinstance(samples, list) or len(samples) != len(phases):
        return None

    def number(item: Any) -> int | None:
        return item if type(item) is int and 0 <= item <= 2**63 - 1 else None

    projected = []
    for row, phase in zip(samples, phases):
        if not isinstance(row, dict) or row.get("phase") != phase:
            return None
        resources = row.get("resources")
        if not isinstance(resources, dict):
            return None
        safe = {key: number(resources.get(key)) for key in (
            "memory_current_bytes", "memory_peak_bytes", "memory_max_bytes", "pids_current", "pids_max",
        )}
        for group, keys in (
            ("memory_events", ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")),
            ("pids_events", ("max",)),
            ("tmp", ("used_bytes", "capacity_bytes")),
            ("dev_shm", ("used_bytes", "capacity_bytes")),
        ):
            source = resources.get(group)
            safe[group] = {key: number(source.get(key)) if isinstance(source, dict) else None for key in keys}
        projected.append({"phase": phase, "resources": safe})
    return {"schema": 1, "scenario": scenario, "launch_outcome": value["launch_outcome"],
            "samples": projected}


def _admin_autolist_sample(case: ET.Element) -> dict[str, int] | None:
    properties = case.findall("properties/property[@name='admin_autolist_v1']")
    if len(properties) != 1:
        return None
    raw = properties[0].get("value", "")
    if len(raw) > 64 or not raw.isascii():
        return None
    try:
        values = json.loads(raw)
    except ValueError:
        return None
    if (not isinstance(values, list) or len(values) != 3
            or not all(type(n) is int and 0 <= n < 2**31 for n in values)):
        return None
    return dict(zip(("click_to_candidate_visible_ms", "api_gets", "dom_rows"), values, strict=True))


@lru_cache(maxsize=1)
def _backend_error_literals() -> frozenset[str]:
    literals = set()
    for directory in ("services", "adapters", "jobs", "routes"):
        for path in (ROOT / "backend/fwrouter_api" / directory).glob("*.py"):
            if path.is_file() and not path.is_symlink():
                literals.update(re.findall(r"""["']([A-Z][A-Z0-9]{1,24}_[A-Z0-9_]{2,80})["']""",
                                           path.read_text(encoding="utf-8")))
    return frozenset(literals)


def _failure_sites(case: ET.Element) -> dict[str, list[str]]:
    """Publish only known test locations and fixed categories, never assertion values."""
    text = "\n".join(child.text or "" for child in case if child.tag in {"failure", "error"})
    matches = re.findall(r"(?m)^(?:/workspace/)?tests/application_acceptance/([a-zA-Z0-9_]+\.py):([1-9][0-9]{0,4}):", text)
    # Pytest embeds whole test functions in the traceback. Those include
    # every expected error code, even when none of them actually occurred.
    failures = [child for child in case if child.tag in {"failure", "error"}]
    details = []
    for failure in failures:
        trace = failure.text or ""
        errors = re.findall(r"(?m)^E +(.+)$", trace)
        details.append(failure.get("message", ""))
        details.extend(errors or [trace])
    for prop in case.findall("./properties/property[@name='fixed_generation_failure']"):
        details.append(prop.get("value", ""))
    text = "\n".join(details)
    known = {p.name for p in (ROOT / "tests/application_acceptance").glob("*.py")}
    categories = {
        "AssertionError", "AttributeError", "KeyError", "TypeError", "ValueError", "TimeoutError",
        "PermissionError", "RuntimeError", "FileNotFoundError", "ConnectionRefusedError", "OperationalError",
    }
    # Match only error literals shipped in the reviewed backend. Never
    # propagate arbitrary values from an HTTP response or assertion message.
    candidates = set(re.findall(r"\b[A-Z][A-Z0-9]{1,24}_[A-Z0-9_]{2,80}\b", text))
    if candidates:
        categories.update(candidates & _backend_error_literals())
    modes = re.findall(r"'(mode|applied_mode|live_global_mode)': '(direct|vpn|selective|unknown)'", text)
    categories.update({
        "startup_recovery_failed", "startup_recovery_not_completed", "readiness_deadline_exceeded",
        "worker_exited_before_readiness", "invalid_readiness_timing",
    })
    for name in ("live_routing", "selector", "intended_routing", "scoped_subject_routing",
                 "xray_subscription_profiles", "dnsmasq_reconcile", "fixed_owner_pending",
                 "fixed_routing_state_unverified", "fixed_server_ttl_unverified",
                 "fixed_generation_context_changed_during_proof", "core_apply_state_unverified",
                 "core_applied_generation_unowned", "core_native_readback_unavailable",
                 "core_native_enforcement_unproven", "core_applied_routing_mismatch", "core_live_dataplane_unready"):
        if f"startup={name}" in text:
            categories.add(f"startup={name}")
    browser_errors = {
        "profile", "launch", "dns", "name_not_resolved", "no_a", "no_https", "address_unreachable",
        "negotiation", "response", "unexpected", "timeout", "timed_out", "certificate", "resolver",
        "no_ech_evidence", "https_order",
        "quic_response", "connection", "empty_response", "tls", "cert", "ssl", "ech", "http",
        "blocked", "aborted", "network", "tcp_missing", "udp_missing", "tcp_wrong_peer",
        "ssl_protocol_error", "ssl_version", "ssl_bad_record",
        "udp_wrong_peer", "redir", "tproxy", "no_tcp", "no_udp", "no_reply",
    }
    for prop in case.findall("./properties/property[@name='browser_path_failures']"):
        text += "\n" + prop.get("value", "")
    for mode, origin, codes in re.findall(r"ech=(direct|vpn|blocked)\.(hidden|plain)\.([a-z_,]{1,180})", text):
        safe = sorted(browser_errors.intersection(codes.split(",")))
        if safe:
            categories.add(f"ech={mode}.{origin}." + ",".join(safe))
    if modes:
        categories.update(f"{key}={value}" for key, value in modes)
    if "'live_global_mode': None" in text:
        categories.add("live_global_mode=None")
    return {
        "frames": [f"{file}:{line}" for file, line in matches if file in known][-5:],
        "categories": sorted(item for item in categories if item in text or "=" in item)[:16],
    }


def validate_junit(path: Path, suite: str) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_RECEIPT_BYTES:
        raise NotRun("acceptance JUnit receipt is missing or exceeds its bound")
    try:
        root = ET.parse(path).getroot()
        cases = root.findall(".//testcase")
    except (ET.ParseError, OSError) as exc:
        raise NotRun("acceptance JUnit receipt is invalid") from exc
    failures = sum(case.find("failure") is not None for case in cases)
    errors = sum(case.find("error") is not None for case in cases)
    skipped = sum(case.find("skipped") is not None for case in cases)
    if not cases:
        raise NotRun("acceptance run reported no test cases")
    nodeids: list[str] = []
    statuses: dict[str, str] = {}
    browser_resources: dict[str, Any] = {}
    admin_sample = None
    for case in cases:
        module = case.get("classname", "").strip()
        name = case.get("name", "").strip()
        if not module.startswith("tests.application_acceptance.") or not name:
            raise NotRun("JUnit case does not identify an acceptance source node")
        nodeid = module.replace(".", "/") + ".py::" + name
        nodeids.append(nodeid)
        node = case.find("failure") is not None or case.find("error") is not None
        was_skipped = case.find("skipped") is not None
        statuses[nodeid] = "failed" if node else "skipped" if was_skipped else "passed"
        diagnostic = _browser_resource_diagnostic(case, nodeid)
        if diagnostic is not None:
            browser_resources[nodeid] = diagnostic
        if (suite == "provider-cohort" and statuses[nodeid] == "passed"
                and nodeid == "tests/application_acceptance/test_browser_locale.py::"
                              "test_real_chromium_provider_exclusive_control_persists_and_excludes_auto_candidate"):
            admin_sample = _admin_autolist_sample(case)
    expected = expected_acceptance_nodeids(suite)
    if len(nodeids) != len(set(nodeids)) or set(nodeids) != expected:
        raise NotRun("JUnit acceptance node IDs do not match the selected suite contract")
    result = {"tests": len(cases), "failures": failures, "errors": errors,
              "skipped": skipped, "nodeids": sorted(nodeids), "node_status": statuses}
    if failures or errors:
        result["failure_sites"] = {key: _failure_sites(case) for key, case in zip(nodeids, cases, strict=True)
                                   if statuses[key] == "failed"}
    if browser_resources:
        result["browser_resource_diagnostics"] = browser_resources
    if admin_sample is not None:
        result["admin_autolist_v1"] = admin_sample
    return result


def runtime_preflight_code() -> str:
    """Minimal in-container profile check before pytest imports application code."""
    return r'''import hashlib, importlib.metadata, json, os, pathlib, subprocess, sys
p = json.loads(pathlib.Path("/run/fwrouter-acceptance/profile.json").read_text())
assert p["schema"] == "fwrouter-acceptance-profile/v2"
assert p["profile"] in {"hosted-native-process", "hosted-kernel-preflight", "hosted-kernel-dataplane", "hosted-kernel-packet"}
if p["profile"] != "hosted-kernel-packet":
    handoff = p["mihomo_handoff"]
    assert handoff == {"address":"172.18.0.1", "subnet":"172.18.0.0/24", "gateway":"172.18.0.254"}
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((handoff["address"], 0))
kernel_mode = p["profile"] in {"hosted-kernel-preflight", "hosted-kernel-dataplane", "hosted-kernel-packet"}
assert p["suite_nonce"] and sys.version_info[:2] == (3, 11)
assert len(p["plan_digest"]) == 64 and all(c in "0123456789abcdef" for c in p["plan_digest"])
def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
for name, key in (("xray", "xray"), ("mihomo", "mihomo"), ("chromium", "chromium")):
    item = p[key]; path = pathlib.Path(item["path"])
    assert path.is_file() and not path.is_symlink()
    assert sha(path) == item["sha256"]
    args = {"xray": ["version"], "mihomo": ["-v"], "chromium": ["--version"]}[name]
    check = subprocess.run([str(path), *args], capture_output=True, text=True, timeout=8,
        stdin=subprocess.DEVNULL, env={"PATH":"/usr/bin:/bin","HOME":"/tmp","TMPDIR":"/tmp","LANG":"C.UTF-8","TZ":"UTC"})
    observed = (check.stdout + "\n" + check.stderr)[:4096]
    assert check.returncode == 0 and item["version"] in observed
for name, version in (("pytest", "8.3.5"), ("playwright", "1.55.0"), ("pyee", "13.0.0"), ("greenlet", "3.2.1")):
    assert importlib.metadata.version(name) == version
assert importlib.metadata.version("fastapi") == "0.115.12"
assert importlib.metadata.version("pydantic") == "2.10.6"
revision = json.loads(pathlib.Path("/workspace/.fwrouter-acceptance-revision").read_text())
assert revision["source_revision"] == p["source_revision"]
source_files = []
for base in ("backend/fwrouter_api", "backend/tests", "ui", "tests/application_acceptance", "tests/acceptance"):
    members = list(pathlib.Path("/workspace", base).rglob("*"))
    assert not any(x.is_symlink() for x in members)
    source_files.extend(x for x in members if x.is_file() and "/__pycache__/" not in f"/{x.relative_to('/workspace').as_posix()}/")
source_files.extend((pathlib.Path("/workspace/backend/pyproject.toml"), pathlib.Path("/workspace/tests/gates/requirements-ci.txt")))
source_files.append(pathlib.Path("/workspace/host/libexec/fwrouter/traffic-collect.sh"))
source_files.extend(pathlib.Path("/workspace", name) for name in (
    "host/libexec/fwrouter/dataplane-common.sh", "host/libexec/fwrouter/dataplane-check.sh",
    "host/libexec/fwrouter/dataplane-apply.sh", "host/libexec/fwrouter/dataplane-rollback.sh",
    "host/libexec/fwrouter/dataplane-snapshot-state.py"))
source_files = sorted(source_files, key=lambda item: item.relative_to("/workspace").as_posix())
source_hash = hashlib.sha256(); ui_hash = hashlib.sha256()
for path in source_files:
    relative = path.relative_to("/workspace").as_posix()
    source_hash.update(relative.encode() + b"\0")
    ui_member = relative.startswith("ui/")
    if ui_member: ui_hash.update(relative.encode() + b"\0")
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            source_hash.update(block)
            if ui_member: ui_hash.update(block)
assert set(revision) == {"source_revision", "ui_tree_sha256", "source_manifest_sha256"}
assert source_hash.hexdigest() == revision["source_manifest_sha256"]
assert ui_hash.hexdigest() == revision["ui_tree_sha256"] == p["ui_tree_sha256"]
if kernel_mode:
    assert os.geteuid() == 0 and os.getegid() == 0
    kernel_key = "kernel_preflight" if p["profile"] == "hosted-kernel-preflight" else "kernel_dataplane"
    k = p[kernel_key]
    assert set(k) == {"host_netns_inode_sha256", "dataplane_scripts", "tool_package_versions"}
    assert k["tool_package_versions"] == {
      "nftables":"1.0.6-2+deb12u2", "iproute2":"6.1.0-3", "tcpdump":"4.99.3-1",
      "libpcap0.8":"1.10.3-1", "dnsmasq-base":"2.93-0+fwrouter1~deb12u1", "iptables":"1.8.9-2",
      "bind9-dnsutils":"1:9.18.49-1~deb12u1"}
    own_ns_hash = hashlib.sha256(str(os.stat("/proc/self/ns/net").st_ino).encode()).hexdigest()
    assert own_ns_hash != k["host_netns_inode_sha256"]
    assert os.stat("/proc/self/ns/net").st_ino == os.stat("/proc/1/ns/net").st_ino
    status = pathlib.Path("/proc/self/status").read_text()
    cap_line = next(line for line in status.splitlines() if line.startswith("CapEff:"))
    expected_cap_eff = (1 << 12) | (1 << 13) if p["profile"] == "hosted-kernel-packet" else (1 << 12)
    assert int(cap_line.split()[1], 16) == expected_cap_eff
    expected_scripts = {
      "host/libexec/fwrouter/dataplane-common.sh": "/usr/local/libexec/fwrouter/dataplane-common.sh",
      "host/libexec/fwrouter/dataplane-check.sh": "/usr/local/libexec/fwrouter/dataplane-check.sh",
      "host/libexec/fwrouter/dataplane-apply.sh": "/usr/local/libexec/fwrouter/dataplane-apply.sh",
      "host/libexec/fwrouter/dataplane-rollback.sh": "/usr/local/libexec/fwrouter/dataplane-rollback.sh",
      "host/libexec/fwrouter/dataplane-snapshot-state.py": "/usr/local/libexec/fwrouter/dataplane-snapshot-state.py",
    }
    assert set(k["dataplane_scripts"]) == set(expected_scripts)
    for source, target in expected_scripts.items():
        source_path = pathlib.Path("/workspace", source)
        target_path = pathlib.Path(target)
        expected_sha = k["dataplane_scripts"][source]
        assert source_path.is_file() and not source_path.is_symlink() and sha(source_path) == expected_sha
        assert target_path.is_file() and not target_path.is_symlink() and sha(target_path) == expected_sha
        assert target_path.stat().st_mode & 0o777 == 0o755
    if p["profile"] == "hosted-kernel-packet":
        network = p["network_testbed"]
        assert set(network) == {"role", "host_netns_inode_sha256"}
        assert network["role"] == "router"
        assert network["host_netns_inode_sha256"] == k["host_netns_inode_sha256"]
        capture = p["packet_capture"]
        assert set(capture) == {"libpcap_package_version", "libpcap_api_version_prefix", "capture_worker_sha256"}
        assert capture["libpcap_package_version"] == "1.10.3-1"
        assert capture["libpcap_api_version_prefix"] == "libpcap version 1.10.3"
        worker = pathlib.Path("/workspace/tests/acceptance/packet_capture_worker.py")
        assert worker.is_file() and not worker.is_symlink() and sha(worker) == capture["capture_worker_sha256"]
        package = subprocess.run(["/usr/bin/dpkg-query", "-W", "-f=${Version}", "libpcap0.8"],
            capture_output=True, timeout=5, stdin=subprocess.DEVNULL,
            env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8","TZ":"UTC"})
        assert package.returncode == 0 and package.stdout.decode("ascii").strip() == capture["libpcap_package_version"]
        import ctypes, ctypes.util
        soname = ctypes.util.find_library("pcap")
        assert isinstance(soname, str) and "/" not in soname
        libpcap = ctypes.CDLL(soname)
        libpcap.pcap_lib_version.argtypes = []
        libpcap.pcap_lib_version.restype = ctypes.c_char_p
        api_version = libpcap.pcap_lib_version().decode("ascii")
        assert api_version.startswith(capture["libpcap_api_version_prefix"])
        assert len(api_version) == len(capture["libpcap_api_version_prefix"]) or api_version[len(capture["libpcap_api_version_prefix"])].isspace()
        dns=p["dns_runtime"]
        assert set(dns)=={"dnsmasq_base_package_version","bind9_dnsutils_package_version","iptables_package_version","dnsmasq_version_prefix","dnsmasq_nftset_required"}
        assert dns["dnsmasq_base_package_version"]=="2.93-0+fwrouter1~deb12u1"
        assert dns["bind9_dnsutils_package_version"]=="1:9.18.49-1~deb12u1"
        assert dns["iptables_package_version"]=="1.8.9-2"
        assert dns["dnsmasq_version_prefix"]=="Dnsmasq version 2.93-fwrouter1" and dns["dnsmasq_nftset_required"] is True
        for package,version in (("dnsmasq-base",dns["dnsmasq_base_package_version"]),
                                ("bind9-dnsutils",dns["bind9_dnsutils_package_version"]),
                                ("iptables",dns["iptables_package_version"])):
            result=subprocess.run(["/usr/bin/dpkg-query","-W","-f=${Version}",package],capture_output=True,
                timeout=5,stdin=subprocess.DEVNULL,env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8","TZ":"UTC"})
            assert result.returncode==0 and result.stdout.decode("ascii").strip()==version
        dnsmasq=subprocess.run(["/usr/sbin/dnsmasq","--version"],capture_output=True,timeout=5,
            stdin=subprocess.DEVNULL,env={"PATH":"/usr/sbin:/usr/bin:/bin","LANG":"C.UTF-8","TZ":"UTC"})
        dnsmasq_text=dnsmasq.stdout.decode("ascii")
        assert dnsmasq.returncode==0 and dnsmasq_text.startswith(dns["dnsmasq_version_prefix"] + " ")
        assert "nftset" in dnsmasq_text.splitlines()[1].split()
        dig=subprocess.run(["/usr/bin/dig","-v"],capture_output=True,timeout=5,stdin=subprocess.DEVNULL,
            env={"PATH":"/usr/bin:/bin","LANG":"C.UTF-8","TZ":"UTC"})
        def _dig_version_matches(returncode, stdout, stderr):
            try:
                output=(stdout+stderr).decode("ascii").strip()
            except UnicodeDecodeError:
                return False
            return returncode==0 and output.startswith("DiG 9.18.49")
        assert _dig_version_matches(dig.returncode,dig.stdout,dig.stderr)
else:
    assert "kernel_preflight" not in p and "kernel_dataplane" not in p and "network_testbed" not in p and "packet_capture" not in p
for raw in ("/tmp/fwrouter-home", "/tmp/fwrouter-acceptance-state",
            "/tmp/fwrouter-application-acceptance", "/tmp/fwrouter-receipts"):
    path = pathlib.Path(raw)
    assert not path.is_symlink()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    assert info.st_uid == __import__("os").getuid() and info.st_mode & 0o077 == 0
print(json.dumps({"status":"passed","profile_nonce":p["suite_nonce"],"playwright":importlib.metadata.version("playwright")}))
'''


def kernel_preflight_code() -> str:
    """Run actual nft/ip capability checks inside the owned app netns."""
    return r'''import hashlib, json, os, pathlib, re, shutil, stat, subprocess
p = json.loads(pathlib.Path("/run/fwrouter-acceptance/profile.json").read_text())
assert p["schema"] == "fwrouter-acceptance-profile/v2" and p["profile"] in {"hosted-kernel-preflight", "hosted-kernel-dataplane", "hosted-kernel-packet"}
k = p["kernel_preflight"] if p["profile"] == "hosted-kernel-preflight" else p["kernel_dataplane"]
assert os.geteuid() == 0
status = pathlib.Path("/proc/self/status").read_text()
cap = next(line for line in status.splitlines() if line.startswith("CapEff:"))
expected_cap_eff = ((1 << 12) | (1 << 13)) if p["profile"] == "hosted-kernel-packet" else (1 << 12)
assert int(cap.split()[1], 16) == expected_cap_eff
ns = os.stat("/proc/self/ns/net").st_ino
assert ns == os.stat("/proc/1/ns/net").st_ino
assert hashlib.sha256(str(ns).encode()).hexdigest() != k["host_netns_inode_sha256"]
def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""): h.update(block)
    return h.hexdigest()
paths = {
 "host/libexec/fwrouter/dataplane-common.sh":"/usr/local/libexec/fwrouter/dataplane-common.sh",
 "host/libexec/fwrouter/dataplane-check.sh":"/usr/local/libexec/fwrouter/dataplane-check.sh",
 "host/libexec/fwrouter/dataplane-apply.sh":"/usr/local/libexec/fwrouter/dataplane-apply.sh",
 "host/libexec/fwrouter/dataplane-rollback.sh":"/usr/local/libexec/fwrouter/dataplane-rollback.sh",
 "host/libexec/fwrouter/dataplane-snapshot-state.py":"/usr/local/libexec/fwrouter/dataplane-snapshot-state.py",
}
env = {"PATH":"/usr/sbin:/usr/bin:/sbin:/bin", "HOME":"/tmp", "LANG":"C.UTF-8", "TZ":"UTC"}
last_command, last_stderr, last_exit = "", "", None
last_stdout_bytes, last_stderr_bytes = 0, 0
def redact(text):
    text = re.sub(r"(?i)(password|passwd|secret|token|authorization|api[_-]?key)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED]", text)
    text = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}\b", "[UUID]", text)
    text = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[EMAIL]", text)
    return text[-1024:]
def run(argv):
    proc = subprocess.run(argv, capture_output=True, timeout=8, check=False, env=env)
    global last_command, last_stderr, last_exit, last_stdout_bytes, last_stderr_bytes
    last_command = " ".join([pathlib.Path(argv[0]).name, *argv[1:]])[:256]
    last_stderr = redact(proc.stderr.decode("utf-8", "replace"))
    last_exit = proc.returncode
    last_stdout_bytes, last_stderr_bytes = len(proc.stdout), len(proc.stderr)
    stdout_limit = 65536 if (p["profile"] == "hosted-kernel-packet"
                             and argv == ["/usr/sbin/nft", "-j", "list", "ruleset"]) else 8192
    assert last_stdout_bytes <= stdout_limit and last_stderr_bytes <= 4096
    return proc
def checked(argv):
    proc = run(argv)
    if proc.returncode != 0:
        raise RuntimeError("native command failed")
    return proc
result = {"schema":"fwrouter-kernel-preflight/v1", "status":"failed", "tools":{},
          "packages":{}, "scripts":{}, "tproxy_rule_readback":False,
          "nft_check":False, "policy_route_readback":False, "baseline_nft_objects_preserved":False,
          "cleanup":"not_started", "netns_distinct_from_host":True,
          "capabilities_verified":True, "failure_command":None, "failure_exit_code":None,
          "failure_stdout_bytes":None, "failure_stderr_bytes":None,
          "cleanup_failure_type":None}
assert set(k) == {"host_netns_inode_sha256", "dataplane_scripts", "tool_package_versions"}
assert set(k["tool_package_versions"]) == {"nftables", "iproute2", "tcpdump", "libpcap0.8", "dnsmasq-base", "iptables", "bind9-dnsutils"}
assert set(k["dataplane_scripts"]) == set(paths)
for source, target in paths.items():
    expected = k["dataplane_scripts"][source]
    checks = []
    for name, path in (("source", pathlib.Path("/workspace", source)), ("target", pathlib.Path(target))):
        checks.append({"location":name, "exists":path.is_file() and not path.is_symlink(),
                       "sha256_match":path.is_file() and not path.is_symlink() and digest(path) == expected,
                       "mode_0755":path.is_file() and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o755})
    result["scripts"][target] = checks
for name, expected_version in k["tool_package_versions"].items():
    proc = run(["dpkg-query", "-W", "-f=${db:Status-Status}:${Version}", name])
    value = proc.stdout.decode("ascii", "replace").strip() if proc.returncode == 0 else "unavailable"
    result["packages"][name] = {"installed":proc.returncode == 0 and value.startswith("installed:"),
                                "version":value.split(":", 1)[1] if value.startswith("installed:") else None,
                                "locked_version":expected_version}
nft, ip = shutil.which("nft", path=env["PATH"]), shutil.which("ip", path=env["PATH"])
result["tools"] = {"nft":nft, "ip":ip}
if (not all(check["exists"] and check["sha256_match"] and check["mode_0755"]
            for checks in result["scripts"].values() for check in checks)
        or not all(value["installed"] and value["version"] == value["locked_version"]
                   for value in result["packages"].values()) or not nft or not ip):
    result["failure_stage"] = "script_or_tool_preflight"
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    raise SystemExit(2)
def table_routes():
    rows = json.loads(checked([ip, "-j", "-4", "route", "show", "table", "all"]).stdout)
    return [row for row in rows if row.get("table") in (100, "100")]
def table_names(ruleset):
    return {(row["table"].get("family"), row["table"].get("name"))
            for row in ruleset.get("nftables", []) if isinstance(row, dict)
            and isinstance(row.get("table"), dict)}
def baseline_objects(ruleset, own_table):
    def stable(value):
        if isinstance(value, dict):
            if "counter" in value:
                return {key: stable(item) for key, item in value.items() if key not in {"handle", "packets", "bytes"}}
            return {key: stable(item) for key, item in value.items()
                    if key not in {"metainfo", "handle", "packets", "bytes", "expires"}}
        if isinstance(value, list): return [stable(item) for item in value]
        return value
    result = []
    for row in ruleset.get("nftables", []):
        if not isinstance(row, dict): continue
        objects = [value for value in row.values() if isinstance(value, dict)]
        if any(value.get("family") == "inet" and value.get("table") == own_table for value in objects):
            continue
        result.append(json.dumps(stable(row), sort_keys=True, separators=(",", ":")))
    return sorted(result)
table = "fwrouter_preflight_" + p["suite_nonce"][:10]
created_table = created_route = created_rule = False
stage = "initial_namespace_readback"
failed = None
initial_tables, initial_objects = set(), None
try:
    initial = json.loads(checked([nft, "-j", "list", "ruleset"]).stdout)
    initial_tables = table_names(initial)
    assert ("inet", table) not in initial_tables
    initial_objects = baseline_objects(initial, table)
    rules = json.loads(checked([ip, "-j", "-4", "rule", "show"]).stdout)
    routes = table_routes()
    assert not routes and not any(row.get("priority") == 100 or row.get("fwmark") in ("0x100", "256") for row in rules)
    stage = "nft_tproxy_apply_readback"
    checked([nft,"add","table","inet",table]); created_table = True
    checked([nft,"add","chain","inet",table,"prerouting","{","type","filter","hook","prerouting","priority","mangle",";","policy","accept",";","}"])
    checked([nft,"-c","add","rule","inet",table,"prerouting","meta","l4proto","udp","tproxy","to",":12345","meta","mark","set","0x100"])
    result["nft_check"] = True
    checked([nft,"add","rule","inet",table,"prerouting","meta","l4proto","udp","tproxy","to",":12345","meta","mark","set","0x100"])
    listed = checked([nft,"-j","list","table","inet",table]).stdout.decode("utf-8","strict")
    assert "tproxy" in listed and "12345" in listed and ("0x100" in listed or "256" in listed)
    result["tproxy_rule_readback"] = True
    stage = "ip_policy_route_apply_readback"
    checked([ip,"-4","route","replace","local","default","dev","lo","table","100"]); created_route = True
    checked([ip,"-4","rule","add","priority","100","fwmark","0x100","table","100"]); created_rule = True
    route_rows = table_routes()
    rule_rows = json.loads(checked([ip,"-j","-4","rule","show"]).stdout)
    assert any(row.get("type")=="local" and row.get("dst")=="default" and row.get("dev")=="lo" for row in route_rows)
    assert any(row.get("priority")==100 and row.get("fwmark") in ("0x100","256") and row.get("table") in (100,"100") for row in rule_rows)
    result["policy_route_readback"] = True
except Exception as exc:
    failed = type(exc).__name__
    result["failure_stage"] = stage
    result["failure_type"] = failed
    result["failure_command"] = last_command or None
    result["failure_exit_code"] = last_exit
    result["failure_stdout_bytes"] = last_stdout_bytes if last_command else None
    result["failure_stderr_bytes"] = last_stderr_bytes if last_command else None
    result["stderr_tail"] = redact(last_stderr)
finally:
    stage = "cleanup"
    cleanup = True
    if created_rule: cleanup &= run([ip,"-4","rule","del","priority","100","fwmark","0x100","table","100"]).returncode == 0
    if created_route: cleanup &= run([ip,"-4","route","del","local","default","dev","lo","table","100"]).returncode == 0
    if created_table: cleanup &= run([nft,"delete","table","inet",table]).returncode == 0
    try:
        final_ruleset = json.loads(checked([nft,"-j","list","ruleset"]).stdout)
        final_tables = table_names(final_ruleset)
        final_objects = baseline_objects(final_ruleset, table)
        remaining_routes = table_routes()
        remaining_rules = json.loads(checked([ip,"-j","-4","rule","show"]).stdout)
        baseline_preserved = initial_objects is not None and initial_objects == final_objects
        result["baseline_nft_objects_preserved"] = baseline_preserved
        clean = (cleanup and ("inet", table) not in final_tables and initial_tables.issubset(final_tables)
                 and baseline_preserved
                 and not remaining_routes
                 and not any(row.get("priority")==100 and row.get("fwmark") in ("0x100","256") for row in remaining_rules))
        result["cleanup"] = "verified" if clean else "failed"
        if not clean:
            result["cleanup_failure_type"] = "CleanupVerificationFailed"
            if failed is None:
                result["failure_stage"] = "cleanup"
                result["failure_type"] = "CleanupVerificationFailed"
                failed = "CleanupVerificationFailed"
    except Exception as exc:
        result["cleanup"] = "failed"
        result["cleanup_failure_type"] = type(exc).__name__
        if failed is None:
            result["failure_stage"] = "cleanup"
            result["failure_type"] = type(exc).__name__
            failed = type(exc).__name__
if failed is None:
    result["status"] = "passed"
print(json.dumps(result, sort_keys=True, separators=(",", ":")))
raise SystemExit(0 if result["status"] == "passed" else 2)
'''


def _packet_tmpfs_failure_summary(raw_stdout: bytes, *, role: str) -> dict[str, Any] | None:
    if role not in {"router", "client", "endpoint"} or len(raw_stdout) > 4096:
        return None
    try:
        value = json.loads(raw_stdout)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict) or value.get("status") != "failed" or value.get("role") != role:
        return None
    predicates = {
        "role_validation": {"fixed_role"},
        "tmp_directory_stat": {"readable_tmp_directory_stat"},
        "tmp_directory_shape": {"real_directory"},
        "tmp_directory_owner": {"root_owned_directory"},
        "tmp_directory_mode": {"sticky_world_writable_1777"},
        "mountinfo_read": {"readable_ascii_mountinfo"},
        "mount_shape": {"exactly_one_tmp_mount", "complete_mountinfo_record"},
        "filesystem": {"tmpfs_required"},
        "size_option": {"exactly_one_size_option"},
        "size_format": {"bounded_size_syntax"},
        "mount_flags": {"required_tmpfs_flags", "compatible_explicit_mode"},
        "mount_size": {"exact_role_size"},
    }
    stage, predicate = value.get("stage"), value.get("predicate")
    if (not isinstance(stage, str) or not isinstance(predicate, str)
            or predicate not in predicates.get(stage, set())):
        return None
    allowed_fields = {"status", "role", "stage", "predicate", "tmp_mount_count", "filesystem_types",
                      "observed_flags", "size_option_count", "size_bytes", "tmp_directory_kind",
                      "tmp_directory_uid", "tmp_directory_gid", "tmp_directory_mode"}
    if set(value) - allowed_fields:
        return None
    summary: dict[str, Any] = {"status": "failed", "role": role, "stage": stage, "predicate": predicate}
    count = value.get("tmp_mount_count")
    if count is not None:
        if not isinstance(count, int) or isinstance(count, bool) or count < 0 or count > 4096:
            return None
        summary["tmp_mount_count"] = count
    filesystem_types = value.get("filesystem_types")
    if filesystem_types is not None:
        if (not isinstance(filesystem_types, list) or len(filesystem_types) > 2
                or any(not isinstance(item, str) or item not in {"tmpfs", "other"} for item in filesystem_types)):
            return None
        summary["filesystem_types"] = filesystem_types
    directory_kind = value.get("tmp_directory_kind")
    if directory_kind is not None:
        if directory_kind not in {"unavailable", "symlink", "directory", "other"}:
            return None
        summary["tmp_directory_kind"] = directory_kind
    for field, maximum in (("tmp_directory_uid", 2**31 - 1), ("tmp_directory_gid", 2**31 - 1),
                           ("tmp_directory_mode", 0o7777)):
        item = value.get(field)
        if item is not None:
            if not isinstance(item, int) or isinstance(item, bool) or item < 0 or item > maximum:
                return None
            summary[field] = item
    observed_flags = value.get("observed_flags")
    safe_flags = {"rw", "ro", "noexec", "exec", "nosuid", "suid", "nodev", "dev", "mode=1777", "mode=other"}
    if observed_flags is not None:
        if (not isinstance(observed_flags, list) or len(observed_flags) > len(safe_flags)
                or any(not isinstance(item, str) or item not in safe_flags for item in observed_flags)):
            return None
        summary["observed_flags"] = observed_flags
    size_count = value.get("size_option_count")
    if size_count is not None:
        if not isinstance(size_count, int) or isinstance(size_count, bool) or size_count < 0 or size_count > 4096:
            return None
        summary["size_option_count"] = size_count
    size_bytes = value.get("size_bytes")
    if "size_bytes" in value:
        if (size_bytes is not None and
                (not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 0
                 or size_bytes > 10**20)):
            return None
        summary["size_bytes"] = size_bytes
    return summary


def _runtime_preflight_failure_summary(stderr: bytes) -> dict[str, Any] | None:
    """Project the fixed Python preflight traceback to its source statement only."""
    if not isinstance(stderr, bytes) or not stderr or len(stderr) > 16 * 1024:
        return None
    text = stderr.decode("utf-8", "replace")
    frames = list(re.finditer(r'File "<string>", line ([0-9]+),', text))
    if not frames:
        return None
    line_number = int(frames[-1].group(1))
    code = runtime_preflight_code()
    try:
        tree = ast.parse(code, filename="<acceptance-runtime-preflight>")
    except SyntaxError:
        return None
    candidates = [node for node in ast.walk(tree)
                  if isinstance(node, ast.stmt)
                  and getattr(node, "lineno", 0) <= line_number <= getattr(node, "end_lineno", 0)]
    if not candidates:
        return None
    statement = min(candidates, key=lambda node: (node.end_lineno - node.lineno, -node.lineno))
    source_statement = ast.get_source_segment(code, statement)
    if not isinstance(source_statement, str) or not source_statement.strip():
        return None
    source_statement = source_statement.strip()
    if len(source_statement.encode("utf-8")) > 768:
        return None
    known_exceptions = {
        "AssertionError", "OSError", "FileNotFoundError", "PermissionError", "RuntimeError",
        "ValueError", "KeyError", "TypeError", "TimeoutExpired", "CalledProcessError",
        "ModuleNotFoundError", "ImportError", "SystemExit", "IndexError", "AttributeError",
        "NameError", "UnicodeError", "JSONDecodeError", "OverflowError", "NotImplementedError",
    }
    exception_type = None
    for row in reversed(text.splitlines()):
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)(?::.*)?$", row.strip())
        if match:
            candidate = match.group(1).rsplit(".", 1)[-1]
            if candidate in known_exceptions:
                exception_type = candidate
                break
            if candidate.endswith(("Error", "Exception", "Exit")):
                exception_type = "Other"
                break
    if exception_type is None:
        return None
    return {"line": line_number, "exception_type": exception_type,
            "statement": source_statement}


def _docker_exec_small(argv: list[str], *, cwd: Path, env: dict[str, str], stage: str, role: str,
                       timeout: int = 20) -> str:
    allowed_roles = {"application", "router", "client", "endpoint"}
    allowed_stages = {"packet_tmpfs_mount_readback", "container_runtime_profile_preflight"}
    if stage not in allowed_stages or role not in allowed_roles:
        raise NotRun("fixed container preflight diagnostic scope is invalid")
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun(f"bounded container preflight failed stage={stage} role={role} error={type(exc).__name__}") from exc
    if proc.returncode or len(proc.stdout) > 16384 or len(proc.stderr) > 16384:
        if stage == "packet_tmpfs_mount_readback":
            detail = _packet_tmpfs_failure_summary(proc.stdout, role=role)
        else:
            detail = _runtime_preflight_failure_summary(proc.stderr)
        summary = json.dumps(detail, sort_keys=True, separators=(",", ":")) if detail is not None else "unavailable"
        raise NotRun(f"container runtime preflight failed stage={stage} role={role} exit={proc.returncode} "
                     f"stdout_bytes={len(proc.stdout)} stderr_bytes={len(proc.stderr)} diagnostic={summary}")
    return proc.stdout.decode("utf-8", "replace")


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    payload = json.dumps(receipt, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    if len(payload) > MAX_RECEIPT_BYTES:
        raise NotRun("acceptance receipt exceeded its size bound")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise NotRun("receipt destination is not a regular file")
    fd, temp_name = tempfile.mkstemp(prefix=".acceptance-receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    # Read back before resource cleanup; cleanup is gated on a durable receipt.
    observed = json.loads(path.read_text(encoding="utf-8"))
    if observed.get("schema_version") != 1 or observed.get("suite_nonce") != receipt.get("suite_nonce"):
        raise NotRun("acceptance receipt validation failed")


def _startup_diagnostic_marker(status: str, reason: str) -> dict[str, Any]:
    return {"schema": "fwrouter-startup-failure-diagnostic/v1", "status": status,
            "reason": reason, "qualification_evidence": False}


def _diagnostic_number(value: Any, *, maximum: float) -> int | float | None:
    if type(value) not in {int, float}:
        return None
    if type(value) is int:
        return value if 0 <= value <= maximum else None
    try:
        if not math.isfinite(value) or value < 0 or value > maximum:
            return None
        return round(value, 4)
    except (OverflowError, ValueError):
        return None


def project_startup_failure_diagnostic(raw: bytes) -> dict[str, Any] | None:
    """Project only fixed scalar startup evidence; never retain logs or bootstrap payloads."""
    if len(raw) > STARTUP_DIAGNOSTIC_INPUT_LIMIT:
        return _startup_diagnostic_marker("unavailable", "input_size_exceeded")
    try:
        metrics = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        return _startup_diagnostic_marker("unavailable", "invalid_json")
    if not isinstance(metrics, dict) or metrics.get("schema") != "fwrouter-runtime-scale-metrics/v1":
        return _startup_diagnostic_marker("unavailable", "invalid_schema")
    if metrics.get("startup_ready") is True:
        return None
    if metrics.get("startup_ready") is not False:
        return None
    if metrics.get("status") != "failed":
        return _startup_diagnostic_marker("unavailable", "inconsistent_failure_status")
    failure = metrics.get("startup_readiness_failure")
    if not isinstance(failure, dict):
        return _startup_diagnostic_marker("unavailable", "failure_record_missing")
    failure_code = failure.get("failure")
    qualification = failure.get("startup_qualification")
    if (not isinstance(failure_code, str) or failure_code not in _STARTUP_DIAGNOSTIC_FAILURES
            or not isinstance(qualification, str) or qualification not in _STARTUP_DIAGNOSTIC_QUALIFICATIONS):
        return _startup_diagnostic_marker("unavailable", "unsupported_failure_shape")
    deadline = _diagnostic_number(failure.get("readiness_deadline_seconds"), maximum=120)
    elapsed = _diagnostic_number(failure.get("readiness_elapsed_seconds"), maximum=120)
    if deadline is None or elapsed is None:
        return _startup_diagnostic_marker("unavailable", "invalid_readiness_timing")
    result: dict[str, Any] = {
        "schema": "fwrouter-startup-failure-diagnostic/v1", "status": "captured",
        "qualification_evidence": False, "failure": failure_code, "qualification": qualification,
        "readiness_deadline_seconds": deadline, "readiness_elapsed_seconds": elapsed,
    }
    exit_code = failure.get("worker_exit_at_deadline")
    if type(exit_code) is int and -255 <= exit_code <= 255:
        result["worker_exit_code"] = exit_code
    resources = failure.get("resources_at_failure")
    if isinstance(resources, dict) and resources.get("scope") == "owned_api_worker":
        safe_resources: dict[str, Any] = {"scope": "owned_api_worker"}
        for key, maximum in (("process_cpu_seconds", 3600), ("rss_kib", 2**31 - 1),
                             ("hwm_kib", 2**31 - 1), ("threads", 65536)):
            value = _diagnostic_number(resources.get(key), maximum=maximum)
            if value is not None:
                safe_resources[key] = value
        result["resources"] = safe_resources
    signal_status = failure.get("diagnostic_status")
    if isinstance(signal_status, str) and signal_status in {"sent", "worker_exited_before_signal"}:
        result["traceback_signal"] = signal_status
    termination = failure.get("termination")
    termination_status = termination.get("status") if isinstance(termination, dict) else None
    if isinstance(termination_status, str) and termination_status in {
        "reaped", "pending_fixture_cleanup", "already_exited",
    }:
        result["termination"] = termination_status

    phase_views: dict[str, Any] = {}
    for key, label in (("phase_diagnostics_at_deadline", "at_deadline"),
                       ("phase_diagnostics_after_stop", "after_stop")):
        phases = failure.get(key)
        if not isinstance(phases, dict):
            continue
        phase_status = phases.get("status")
        if not isinstance(phase_status, str) or phase_status not in {"parsed", "unavailable"}:
            return _startup_diagnostic_marker("unavailable", "invalid_phase_status")
        phase_result: dict[str, Any] = {"status": phase_status}
        tail_bytes = phases.get("tail_bytes")
        if type(tail_bytes) is int and 0 <= tail_bytes <= 16 * 1024:
            phase_result["tail_bytes"] = tail_bytes
        events = phases.get("events", [])
        if not isinstance(events, list) or len(events) > 128:
            return _startup_diagnostic_marker("unavailable", "invalid_phase_events")
        projected_events = []
        for event in events[-32:]:
            if not isinstance(event, dict):
                return _startup_diagnostic_marker("unavailable", "invalid_phase_event")
            phase = event.get("phase")
            event_kind = event.get("event")
            if (not isinstance(phase, str) or phase not in _STARTUP_DIAGNOSTIC_PHASES
                    or not isinstance(event_kind, str) or event_kind not in {"enter", "exit"}):
                return _startup_diagnostic_marker("unavailable", "unsupported_phase_event")
            projected_event: dict[str, Any] = {"phase": phase, "event": event_kind}
            call = event.get("call")
            if type(call) is int and 0 <= call <= 10_000:
                projected_event["call"] = call
            if event_kind == "exit":
                for field in ("wall_seconds", "cpu_seconds"):
                    value = _diagnostic_number(event.get(field), maximum=600)
                    if value is not None:
                        projected_event[field] = value
            projected_events.append(projected_event)
        phase_result["events"] = projected_events
        phase_views[label] = phase_result
    if phase_views:
        result["phases"] = phase_views
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > STARTUP_DIAGNOSTIC_OUTPUT_LIMIT:
        return _startup_diagnostic_marker("unavailable", "projection_size_exceeded")
    return result


def read_startup_failure_diagnostic(path: Path) -> dict[str, Any] | None:
    """Read a single bounded regular receipt without following symlinks."""
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
                             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return _startup_diagnostic_marker("unavailable", "receipt_missing")
    except OSError:
        return _startup_diagnostic_marker("unavailable", "receipt_unreadable")
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return _startup_diagnostic_marker("unavailable", "receipt_not_regular")
        if info.st_size > STARTUP_DIAGNOSTIC_INPUT_LIMIT:
            return _startup_diagnostic_marker("unavailable", "input_size_exceeded")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(STARTUP_DIAGNOSTIC_INPUT_LIMIT + 1)
        if len(raw) > STARTUP_DIAGNOSTIC_INPUT_LIMIT:
            return _startup_diagnostic_marker("unavailable", "input_size_exceeded")
        return project_startup_failure_diagnostic(raw)
    finally:
        os.close(descriptor)


def attach_startup_failure_diagnostic(receipt: dict[str, Any], metrics_path: Path) -> None:
    """Attach diagnostic-only startup detail only when the fixed scale node failed."""
    tests = receipt.get("tests")
    node_status = tests.get("node_status") if isinstance(tests, dict) else None
    if not isinstance(node_status, dict) or node_status.get(_STARTUP_DIAGNOSTIC_NODEID) != "failed":
        return
    projection = read_startup_failure_diagnostic(metrics_path)
    receipt["startup_failure_diagnostic"] = projection or _startup_diagnostic_marker(
        "unavailable", "startup_metrics_not_applicable",
    )


def mark_cleanup_unconfirmed(receipt: dict[str, Any], reason: str) -> None:
    receipt["cleanup"] = "cleanup_unconfirmed"
    if receipt.get("status") in {"passed", "partial"}:
        receipt["status"] = "failed"
        receipt["reason"] = f"acceptance result downgraded because cleanup was unconfirmed: {reason}"


def runtime_cleanup_plan(*, creation_attempted: bool, packet_mode: bool,
                         network_id: str | None) -> tuple[bool, set[str]]:
    """Bound Compose resource discovery to runs that attempted runtime creation."""
    if not creation_attempted:
        return False, set()
    if packet_mode:
        return True, set(PACKET_NETWORKS)
    return False, {"isolated"} if network_id else set()


def _docker_id_present(kind: str, identifier: str, *, cwd: Path, env: dict[str, str]) -> bool:
    if kind == "container":
        argv = ["docker", "ps", "--all", "--quiet", "--no-trunc", "--filter", f"id={identifier}"]
    elif kind == "network":
        argv = ["docker", "network", "ls", "--quiet", "--no-trunc", "--filter", f"id={identifier}"]
    else:
        raise NotRun("unsupported resource absence check")
    return bool(_docker_text(argv, cwd=cwd, env=env))


def valid_image_measurements(value: Any, *, require_complete_docker_root: bool = False) -> bool:
    legacy_fields = {
        "base_image_present_before_build", "base_image_inspect_seconds",
        "compose_build_seconds", "built_image_bytes",
    }
    pull_fields = {"base_image_pull_seconds", "base_image_pull_count"}
    docker_root_fields = {"docker_root_budget_bytes", "docker_root_samples"}
    allowed = {frozenset(legacy_fields), frozenset(legacy_fields | pull_fields),
               frozenset(legacy_fields | pull_fields | docker_root_fields)}
    if not isinstance(value, dict) or frozenset(value) not in allowed:
        return False
    if not isinstance(value["base_image_present_before_build"], bool):
        return False
    duration_fields = ["base_image_inspect_seconds", "compose_build_seconds"]
    if "base_image_pull_seconds" in value:
        duration_fields.append("base_image_pull_seconds")
    for field in duration_fields:
        duration = value[field]
        if not isinstance(duration, (int, float)) or isinstance(duration, bool):
            return False
        try:
            valid = math.isfinite(float(duration)) and duration >= 0
        except (OverflowError, TypeError, ValueError):
            valid = False
        if not valid:
            return False
    if "base_image_pull_count" in value:
        pull_count = value["base_image_pull_count"]
        if not isinstance(pull_count, int) or isinstance(pull_count, bool) or pull_count not in {0, 1}:
            return False
        if value["base_image_present_before_build"] and pull_count != 0:
            return False
    size = value["built_image_bytes"]
    if size is not None and (not isinstance(size, int) or isinstance(size, bool) or size <= 0):
        return False
    if docker_root_fields & value.keys():
        if (not docker_root_fields <= value.keys()
                or value["docker_root_budget_bytes"] != DOCKER_ROOT_COLD_PULL_MIN_FREE_BYTES
                or not isinstance(value["docker_root_samples"], dict)):
            return False
        samples = value["docker_root_samples"]
        if set(samples) - {"before_pull", "after_pull", "after_build", "after_tests", "after_cleanup"}:
            return False
        required_samples = {"before_pull", "after_pull", "after_build", "after_tests", "after_cleanup"}
        if require_complete_docker_root and set(samples) != required_samples:
            return False
        for sample in samples.values():
            if (not isinstance(sample, dict)
                    or set(sample) != {"path_sha256", "device_major", "device_minor", "total_bytes",
                                      "used_bytes", "available_bytes"}
                    or not SHA_RE.fullmatch(str(sample.get("path_sha256", "")))):
                return False
            for key in ("device_major", "device_minor", "total_bytes", "used_bytes", "available_bytes"):
                item = sample[key]
                if not isinstance(item, int) or isinstance(item, bool) or item < 0:
                    return False
            if (sample["total_bytes"] <= 0 or sample["used_bytes"] > sample["total_bytes"]
                    or sample["available_bytes"] > sample["total_bytes"]):
                return False
    return True


def validate_dependency_image_reference(env: dict[str, str]) -> tuple[str, str]:
    try:
        lock = json.loads(DEPENDENCY_LOCK_PATH.read_text(encoding="utf-8"))
        consumer = json.loads(DEPENDENCY_CONSUMER_LOCK_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise NotRun("checked-in dependency image locks are unavailable or invalid") from exc
    if not isinstance(lock, dict) or not isinstance(consumer, dict):
        raise NotRun("checked-in dependency image locks must be JSON objects")
    lock_digest = hashlib.sha256(json.dumps(
        lock, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")).hexdigest()
    image_ref = consumer.get("image_ref")
    expected_ref = env.get("FWROUTER_ACCEPTANCE_DEPENDENCY_IMAGE")
    if (consumer.get("schema") != "fwrouter-acceptance-dependency-consumer-ref/v1"
            or consumer.get("platform") != "linux/amd64"
            or consumer.get("lock_sha256") != lock_digest
            or env.get("FWROUTER_ACCEPTANCE_DEPENDENCY_LOCK_SHA256") != lock_digest
            or expected_ref != image_ref
            or not isinstance(image_ref, str)
            or not re.fullmatch(r"ghcr\.io/coxf0rd/fwrouter-acceptance-dependencies@sha256:[0-9a-f]{64}", image_ref)
            or lock.get("schema") != "fwrouter-acceptance-dependency-lock/v1"
            or lock.get("platform") != "linux/amd64"):
        raise NotRun("application dependency image reference is not bound to the checked-in amd64 lock")
    apt_versions = {}
    specifications = lock.get("apt_packages")
    if not isinstance(specifications, list) or not specifications:
        raise NotRun("application dependency lock package inventory is invalid")
    package_names = set()
    for specification in specifications:
        match = re.fullmatch(r"([a-z0-9][a-z0-9+.-]*)(?:=([A-Za-z0-9.+:~_-]+))?", specification) \
            if isinstance(specification, str) else None
        if match is None or match.group(1) in package_names:
            raise NotRun("application dependency lock package inventory is invalid")
        package_names.add(match.group(1))
        if match.group(2):
            apt_versions[match.group(1)] = match.group(2)
    if apt_versions != KERNEL_PACKET_TOOL_PACKAGE_VERSIONS:
        raise NotRun("application dependency lock does not pin the complete kernel/packet tool set")
    return image_ref, lock_digest


def measure_docker_root(docker: str, *, cwd: Path, env: dict[str, str]) -> dict[str, int | str]:
    """Read DockerRootDir and its backing filesystem without changing host state."""
    try:
        proc = subprocess.run([docker, "info", "--format", "{{.DockerRootDir}}"], cwd=cwd,
                              env=env, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("bounded Docker root inspection failed") from exc
    if proc.returncode != 0 or len(proc.stdout) > 4096:
        raise NotRun("Docker root inspection failed or exceeded its output bound")
    try:
        raw_path = proc.stdout.decode("utf-8", "strict").strip()
    except UnicodeDecodeError as exc:
        raise NotRun("Docker root inspection returned an invalid path") from exc
    if not raw_path or "\n" in raw_path or "\r" in raw_path:
        raise NotRun("Docker root inspection returned an invalid path")
    root_path = Path(raw_path)
    try:
        resolved = root_path.resolve(strict=True)
        info = resolved.stat()
        if not root_path.is_absolute() or not resolved.is_dir():
            raise OSError("not a directory")
        stats = os.statvfs(resolved)
    except OSError as exc:
        raise NotRun("Docker root backing filesystem cannot be measured") from exc
    total = stats.f_blocks * stats.f_frsize
    available = stats.f_bavail * stats.f_frsize
    if total <= 0 or available < 0 or available > total:
        raise NotRun("Docker root filesystem returned invalid capacity")
    return {
        "path_sha256": hashlib.sha256(os.fsencode(str(resolved))).hexdigest(),
        "device_major": os.major(info.st_dev),
        "device_minor": os.minor(info.st_dev),
        "total_bytes": total,
        "used_bytes": max(0, total - stats.f_bfree * stats.f_frsize),
        "available_bytes": available,
    }


def record_docker_root_sample(measurements: dict[str, Any], stage: str, *, docker: str,
                              cwd: Path, env: dict[str, str], minimum_free: int) -> dict[str, Any]:
    sample = measure_docker_root(docker, cwd=cwd, env=env)
    measurements.setdefault("docker_root_samples", {})[stage] = sample
    if sample["available_bytes"] < minimum_free:
        raise NotRun(f"Docker root free space is below the {stage} acceptance bound")
    return sample


def validate_dependency_base_image(rows: Any, *, image_ref: str,
                                   lock_digest: str) -> dict[str, Any]:
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise NotRun("dependency base image inspect returned an invalid identity")
    image = rows[0]
    repo_digests = image.get("RepoDigests")
    config = image.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    size = image.get("Size")
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", str(image.get("Id", "")))
            or image.get("Os") != "linux" or image.get("Architecture") != "amd64"
            or not isinstance(repo_digests, list)
            or not any(isinstance(item, str) and item.endswith("@" + image_ref.rsplit("@", 1)[1])
                       for item in repo_digests)
            or not isinstance(labels, dict)
            or labels.get("io.fwrouter.acceptance.dependencies.lock-sha256") != lock_digest
            or not isinstance(size, int) or isinstance(size, bool)
            or size <= 0 or size > DOCKER_ROOT_MAX_DEPENDENCY_IMAGE_BYTES):
        raise NotRun("dependency base image digest, manifest label, platform, or size is unqualified")
    return {"image_id": image["Id"], "size_bytes": size,
            "digest": image_ref.rsplit("@", 1)[1], "lock_sha256": lock_digest}


def prepare_dependency_base_image(docker: str, image_ref: str, *, lock_digest: str,
                                  cwd: Path, env: dict[str, str],
                                  receipt: dict[str, Any]) -> dict[str, Any]:
    present, inspect_seconds = _base_image_cache_presence(docker, image_ref, cwd=cwd, env=env)
    measurements = receipt.setdefault("image_measurements", {})
    measurements.update({"base_image_present_before_build": present,
                         "base_image_inspect_seconds": inspect_seconds,
                         "base_image_pull_seconds": 0.0, "base_image_pull_count": 0,
                         "docker_root_budget_bytes": DOCKER_ROOT_COLD_PULL_MIN_FREE_BYTES,
                         "docker_root_samples": {}})
    record_docker_root_sample(
        measurements, "before_pull", docker=docker, cwd=cwd, env=env,
        minimum_free=(DOCKER_ROOT_WARM_BUILD_MIN_FREE_BYTES if present
                      else DOCKER_ROOT_COLD_PULL_MIN_FREE_BYTES))
    pull_record = {"status": "cached" if present else "not_started", "attempts": 0,
                   "exit_code": None, "duration_seconds": 0.0, "stderr": ""}
    receipt["dependency_base_image"] = pull_record
    if not present:
        started = time.monotonic()
        result = _docker_exec_capture([docker, "pull", "--platform", "linux/amd64", image_ref],
                                     cwd=cwd, env=env, timeout=300)
        duration = round(time.monotonic() - started, 3)
        measurements["base_image_pull_seconds"] = duration
        measurements["base_image_pull_count"] = 1
        pull_record.update({"status": "passed" if result.get("exit_code") == 0 else "failed",
                            "attempts": 1, "exit_code": result.get("exit_code"),
                            "duration_seconds": duration,
                            "stderr": _redact_public(result.get("stderr", ""), limit=2048)})
        if result.get("exit_code") != 0:
            raise NotRun("anonymous dependency image pull failed")
    record_docker_root_sample(measurements, "after_pull", docker=docker, cwd=cwd, env=env,
                              minimum_free=DOCKER_ROOT_WARM_BUILD_MIN_FREE_BYTES)
    rows = _docker_json([docker, "image", "inspect", image_ref], cwd=cwd, env=env,
                        stage="immutable dependency base image inspect")
    receipt["dependency_base_image"] = validate_dependency_base_image(
        rows, image_ref=image_ref, lock_digest=lock_digest)
    receipt["dependency_base_image"]["pull"] = pull_record
    pull_record["status"] = "cached" if present else "passed"
    return receipt["dependency_base_image"]


def prepare_packet_dependency_base_image(docker: str, image_ref: str, *, lock_digest: str,
                                         cwd: Path, env: dict[str, str],
                                         receipt: dict[str, Any]) -> dict[str, str]:
    """Qualify the shared dependency base and retain full image-inspect identity checks."""
    metadata = prepare_dependency_base_image(
        docker, image_ref, lock_digest=lock_digest, cwd=cwd, env=env, receipt=receipt)
    rows = _docker_json([docker, "image", "inspect", image_ref], cwd=cwd, env=env,
                        stage="immutable packet dependency base metadata")
    inherited_env = validate_pinned_python_base_environment(rows, image_ref)
    receipt["packet_base_image_environment"] = {
        "image_id": metadata["image_id"], "digest": metadata["digest"],
        "lock_sha256": lock_digest, "environment_names": sorted(inherited_env),
        "environment_sha256": hashlib.sha256(json.dumps(
            inherited_env, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }
    return inherited_env


def _base_image_cache_presence(docker: str, image: str, *, cwd: Path,
                               env: dict[str, str]) -> tuple[bool, float]:
    started = time.monotonic()
    try:
        proc = subprocess.run([docker, "image", "inspect", image], cwd=cwd, env=env,
                              capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotRun("bounded base-image cache inspection failed") from exc
    elapsed = round(time.monotonic() - started, 3)
    if proc.returncode == 0:
        if len(proc.stdout) > 16 * 1024:
            raise NotRun("base-image cache inspection exceeded its output bound")
        try:
            observed = json.loads(proc.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise NotRun("base-image cache inspection returned invalid JSON") from exc
        if (not isinstance(observed, list) or len(observed) != 1
                or not isinstance(observed[0], dict) or not observed[0].get("Id")):
            raise NotRun("base-image cache inspection returned an invalid image identity")
        return True, elapsed
    stderr = proc.stderr[:4096].decode("utf-8", "replace").lower()
    expected_missing = f"error response from daemon: no such image: {image.lower()}"
    if proc.returncode == 1 and any(line.strip() == expected_missing for line in stderr.splitlines()):
        return False, elapsed
    raise NotRun("base-image cache presence could not be determined")


def prepare_packet_base_image(docker: str, image_ref: str, *, cwd: Path, env: dict[str, str],
                              receipt: dict[str, Any]) -> dict[str, str]:
    if not BASE_IMAGE_RE.fullmatch(image_ref or ""):
        raise NotRun("packet base image reference is not immutable")
    present, inspect_seconds = _base_image_cache_presence(docker, image_ref, cwd=cwd, env=env)
    measurements = receipt.setdefault("image_measurements", {})
    measurements.update({
        "base_image_present_before_build": present,
        "base_image_inspect_seconds": inspect_seconds,
        "base_image_pull_seconds": 0.0,
        "base_image_pull_count": 0,
    })
    pull_record: dict[str, Any] = {
        "status": "cached" if present else "not_started", "attempts": 0,
        "exit_code": None, "duration_seconds": 0.0, "stderr": "",
    }
    receipt["packet_base_image_pull"] = pull_record
    if not present:
        started = time.monotonic()
        result = _docker_exec_capture(
            [docker, "pull", "--platform", "linux/amd64", image_ref],
            cwd=cwd, env=env, timeout=300)
        duration = round(time.monotonic() - started, 3)
        measurements["base_image_pull_seconds"] = duration
        measurements["base_image_pull_count"] = 1
        pull_record.update({
            "status": "passed" if result.get("exit_code") == 0 else "failed",
            "attempts": 1, "exit_code": result.get("exit_code"), "duration_seconds": duration,
            "stderr": _redact_public(result.get("stderr", ""), limit=2048),
        })
        if result.get("exit_code") != 0:
            raise NotRun(f"packet pinned base image pull failed exit_code={result.get('exit_code')}")
    base_image_raw = _docker_json(
        [docker, "image", "inspect", image_ref], cwd=cwd, env=env,
        stage="packet pinned base image inspect")
    inherited_base_env = validate_pinned_python_base_environment(base_image_raw, image_ref)
    base_env_digest = hashlib.sha256(
        json.dumps(inherited_base_env, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    receipt["packet_base_image_environment"] = {
        "image_id": base_image_raw[0]["Id"],
        "digest": image_ref.rsplit("@", 1)[1],
        "metadata_names": sorted(inherited_base_env),
        "metadata_sha256": base_env_digest,
    }
    return inherited_base_env


def run_hosted_acceptance(env: dict[str, str], facts: dict[str, Any], *, suite: str,
                          allow_recovery: bool = False) -> dict[str, Any]:
    if suite == "functional":
        raise NotRun("'functional' is ambiguous; select functional-ordinary or use the full ordinary+provider profile bundle")
    if suite not in {"functional-ordinary", "recovery", *_DIAGNOSTIC_SUITES, *_KERNEL_SUITES} or (suite == "recovery") != allow_recovery:
        raise NotRun("release recovery requires both --suite recovery and --allow-recovery")
    reasons = qualify_host(env, facts)
    if reasons:
        raise NotRun("host qualification failed: " + "; ".join(reasons))
    runner_temp = Path(env["RUNNER_TEMP"]).resolve(strict=True)
    binaries = validate_manifest_inputs(env, runner_temp)
    run_id = uuid.uuid4().hex
    project = f"fwrouter-acceptance-{run_id}"
    allowed_docker_env = {"PATH"}
    docker_env = {key: value for key, value in env.items() if key in allowed_docker_env}
    docker = shutil.which("docker", path=docker_env.get("PATH"))
    if not docker:
        raise NotRun("Docker CLI is unavailable on the qualified hosted runner")
    packet_mode = suite in {_PACKET_DIAGNOSTIC_SUITE, _RUNTIME_SCALE_DIAGNOSTIC_SUITE}
    kernel_preflight = suite in _KERNEL_SUITES
    kernel_dataplane = suite in {*_KERNEL_DATAPLANE_SUITES, _PACKET_DIAGNOSTIC_SUITE,
                                 _RUNTIME_SCALE_DIAGNOSTIC_SUITE}
    kernel_profile = kernel_preflight or kernel_dataplane
    dependency_profile = suite != "recovery"
    if dependency_profile:
        dependency_image_ref, dependency_lock_digest = validate_dependency_image_reference(env)
        selected_base_image = dependency_image_ref
        selected_dockerfile = DEPENDENCY_APPLICATION_DOCKERFILE
    else:
        dependency_lock_digest = ""
        selected_base_image = env["FWROUTER_ACCEPTANCE_BASE_IMAGE"]
        selected_dockerfile = LEGACY_APPLICATION_DOCKERFILE
    root = runner_temp / project
    root.mkdir(mode=0o700)
    artifact_dir = runner_temp / f"{project}-artifacts"
    artifact_dir.mkdir(mode=0o700)
    profile_dir = runner_temp / f"{project}-profile"
    profile_dir.mkdir(mode=0o755)
    profile_path = profile_dir / "profile.json"
    packet_profile_paths = {
        "router": profile_path,
        "client": profile_dir / "client-profile.json",
        "endpoint": profile_dir / "endpoint-profile.json",
    }
    report_path = artifact_dir / "hosted-acceptance-report.json"
    junit_host = artifact_dir / "application-acceptance.xml"
    output_host = artifact_dir / "pytest-output.txt"
    compose_file = ROOT / "tests/acceptance/compose.yaml"
    compose_files = [compose_file]
    if kernel_profile:
        compose_files.append(ROOT / "tests/acceptance/compose.kernel-preflight.yaml")
    if packet_mode:
        compose_files.append(ROOT / "tests/acceptance/compose.packet.yaml")
    compose_args = [part for path in compose_files for part in ("-f", str(path))]
    context = root / "context"
    receipt: dict[str, Any] = {
        "schema_version": 1, "status": "NOTRUN",
        "scope": "hosted-kernel-preflight" if kernel_preflight else "hosted-kernel-packet" if packet_mode else "hosted-kernel-dataplane" if kernel_dataplane else
                 "hosted-native-diagnostic" if suite in _DIAGNOSTIC_SUITES else "hosted-native-process",
        "plan_digest": validate_plan_digest(env.get("FWROUTER_ACCEPTANCE_PLAN_DIGEST", "")),
        "suite_nonce": run_id, "source_revision": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True, check=True).stdout.strip(),
        "project": project, "suite": suite, "base_image": selected_base_image,
        "binary_sha256": {key: value["sha256"] for key, value in binaries.items()},
        "artifacts": {"directory": str(artifact_dir), "report": str(report_path),
                      "junit": str(junit_host), "pytest_log": str(output_host),
                      "profile": str(artifact_dir / "profile.json"),
                      "application_receipt": str(artifact_dir / "application-acceptance-receipt.json"),
                      "native_cli_preflight": str(artifact_dir / "native-cli-preflight.json"),
                      "native_diagnostics": str(artifact_dir / "native-process-diagnostics.json"),
                      "worker_logs": str(artifact_dir / "worker-service-logs.json"),
                      "startup_observations": str(artifact_dir / "startup-observations.json"),
                      "kernel_preflight": str(artifact_dir / "kernel-preflight.json"),
                      "state_summary": str(artifact_dir / "state-snapshot.json"),
                      "compose_logs": str(artifact_dir / "compose-logs.txt")},
        "diagnostic_only": suite in _DIAGNOSTIC_SUITES or kernel_profile,
        "expected_ids": sorted(expected_acceptance_nodeids(suite)),
        "container_confinement": "not_checked", "runtime_creation_attempted": False, "tests": None,
    }
    container_id: str | None = None
    network_id: str | None = None
    packet_container_ids: dict[str, str] = {}
    packet_network_ids: dict[str, str] = {}
    packet_capture_started = False
    runtime_creation_attempted = False
    image_id: str | None = None
    docker_env.update({
        "FWROUTER_ACCEPTANCE_CONTEXT": str(context),
        "FWROUTER_ACCEPTANCE_BASE_IMAGE": selected_base_image,
        "FWROUTER_ACCEPTANCE_DOCKERFILE": selected_dockerfile,
        "FWROUTER_ACCEPTANCE_RUN_ID": run_id,
        "FWROUTER_ACCEPTANCE_PROFILE_FILE": str(profile_path),
        "FWROUTER_ACCEPTANCE_SOURCE_REVISION": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True, check=True).stdout.strip(),
        "COMPOSE_DISABLE_ENV_FILE": "1",
    })
    if packet_mode:
        docker_env.update({
            "FWROUTER_PACKET_CLIENT_PROFILE_FILE": str(packet_profile_paths["client"]),
            "FWROUTER_PACKET_ENDPOINT_PROFILE_FILE": str(packet_profile_paths["endpoint"]),
        })
    docker_env["HOME"] = str(root / "home")
    docker_env["DOCKER_CONFIG"] = str(root / "docker-config")
    Path(docker_env["HOME"]).mkdir(mode=0o700)
    Path(docker_env["DOCKER_CONFIG"]).mkdir(mode=0o700)
    profile: dict[str, Any]
    try:
        tracked = git_files()
        copied = export_build_context(ROOT, context, tracked=tracked,
                                      binaries={key: Path(binaries[key]["source"]) for key in ("xray", "mihomo")},
                                      browser_bundle=Path(binaries["chromium"]["source"]),
                                      source_revision=receipt["source_revision"])
        if copied["chromium_executable_sha256"] != env.get("FWROUTER_ACCEPTANCE_CHROMIUM_BINARY_SHA256"):
            raise NotRun("normalized Chromium executable SHA-256 differs from the provisioned pin")
        fixture = context / "tests/application_acceptance/fixtures/xray.initial.json"
        if not fixture.is_file():
            raise NotRun("credential-free baseline Xray fixture is missing")
        profile = {
            "schema": PROFILE_SCHEMA,
            "profile": "hosted-kernel-preflight" if kernel_preflight else
                       "hosted-kernel-packet" if packet_mode else
                       "hosted-kernel-dataplane" if kernel_dataplane else "hosted-native-process",
            "source_revision": receipt["source_revision"],
            "plan_digest": receipt["plan_digest"],
            "xray": {"path": "/opt/fwrouter-test/bin/xray", "sha256": binaries["xray"]["sha256"],
                     "version": env.get("FWROUTER_ACCEPTANCE_XRAY_VERSION", "")},
            "mihomo": {"path": "/opt/fwrouter-test/bin/mihomo", "sha256": binaries["mihomo"]["sha256"],
                       "version": env.get("FWROUTER_ACCEPTANCE_MIHOMO_VERSION", "")},
            "chromium": {"path": "/opt/fwrouter-test/chromium/chrome-linux64/chrome",
                         "sha256": copied["chromium_executable_sha256"],
                         "bundle_sha256": binaries["chromium"]["sha256"],
                         "version": env.get("FWROUTER_ACCEPTANCE_CHROMIUM_VERSION", "")},
            "playwright_python": env.get("FWROUTER_ACCEPTANCE_PLAYWRIGHT_VERSION", ""),
            "baseline_xray_config_sha256": sha256_file(fixture),
            "ui_tree_sha256": copied["ui_tree_sha256"], "suite_nonce": run_id,
        }
        if not packet_mode:
            profile["mihomo_handoff"] = dict(GENERAL_NETWORK)
        if kernel_profile:
            kernel_profile_field = "kernel_preflight" if kernel_preflight else "kernel_dataplane"
            profile[kernel_profile_field] = {
                "host_netns_inode_sha256": hashlib.sha256(
                    str(os.stat("/proc/self/ns/net").st_ino).encode()).hexdigest(),
                "tool_package_versions": dict(KERNEL_PACKET_TOOL_PACKAGE_VERSIONS),
                "dataplane_scripts": {relative: sha256_file(context / relative)
                                      for relative in KERNEL_SCRIPT_SOURCES},
            }
        if packet_mode:
            profile["profile_owner_uid"] = os.getuid()
            host_netns_hash = hashlib.sha256(str(os.stat("/proc/self/ns/net").st_ino).encode("ascii")).hexdigest()
            profile["network_testbed"] = {"role": "router", "host_netns_inode_sha256": host_netns_hash}
            profile["packet_capture"] = {
                "libpcap_package_version": PACKET_LIBPCAP_PACKAGE_VERSION,
                "libpcap_api_version_prefix": PACKET_LIBPCAP_API_VERSION_PREFIX,
                "capture_worker_sha256": sha256_file(context / "tests/acceptance/packet_capture_worker.py"),
            }
            profile["dns_runtime"] = {
                "dnsmasq_base_package_version": PACKET_DNSMASQ_BASE_VERSION,
                "bind9_dnsutils_package_version": PACKET_BIND9_DNSUTILS_VERSION,
                "iptables_package_version": PACKET_IPTABLES_VERSION,
                "dnsmasq_version_prefix": "Dnsmasq version 2.93-fwrouter1",
                "dnsmasq_nftset_required": True,
            }
        required_versions = [profile["xray"]["version"], profile["mihomo"]["version"],
                             profile["chromium"]["version"], profile["playwright_python"]]
        if not all(isinstance(value, str) and value.strip() for value in required_versions):
            raise NotRun("pinned Xray/Mihomo/Chromium/Playwright version inputs are incomplete")
        if profile["playwright_python"] != "1.55.0":
            raise NotRun("Playwright Python must match the hashed acceptance lock (1.55.0)")
        profile_path.write_text(json.dumps(profile, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        profile_path.chmod(0o444)
        if packet_mode:
            validate_packet_profile_file(profile_path, owner_uid=os.getuid())
        shutil.copyfile(profile_path, artifact_dir / "profile.json")
        (artifact_dir / "profile.json").chmod(0o444)
        if packet_mode:
            for role in ("client", "endpoint"):
                role_profile = {
                    "schema": PROFILE_SCHEMA,
                    "profile": "hosted-kernel-packet",
                    "suite_nonce": run_id,
                    "profile_owner_uid": os.getuid(),
                    "network_testbed": {"role": role, "host_netns_inode_sha256": host_netns_hash},
                    "xray": profile["xray"],
                }
                role_path = packet_profile_paths[role]
                role_path.write_text(json.dumps(role_profile, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                role_path.chmod(0o444)
                validate_packet_profile_file(role_path, owner_uid=os.getuid())
                role_artifact = artifact_dir / f"{role}-profile.json"
                shutil.copyfile(role_path, role_artifact)
                role_artifact.chmod(0o444)
            receipt["packet_host_preflight"] = packet_host_preflight()
            packet_host_path = artifact_dir / "packet-host-preflight.json"
            packet_host_path.write_text(json.dumps(receipt["packet_host_preflight"], sort_keys=True, indent=2)
                                        + "\n", encoding="utf-8")
            receipt["artifacts"]["packet_host_preflight"] = str(packet_host_path)
            receipt["artifacts"]["role_profiles"] = {
                role: str(artifact_dir / f"{role}-profile.json") for role in ("client", "endpoint")}
        else:
            receipt["general_network_host_preflight"] = general_network_host_preflight()
        config = _docker_json([docker, "compose", *compose_args, "-p", project, "config", "--format", "json"],
                              cwd=ROOT, env=docker_env)
        if packet_mode:
            validate_packet_compose_config(
                config, run_id=run_id, profile_paths=packet_profile_paths,
                base_image_ref=selected_base_image)
        else:
            validate_compose_config(config, run_id=run_id, profile_path=profile_path,
                                    kernel_preflight=kernel_profile,
                                    base_image_ref=selected_base_image,
                                    application_dockerfile=selected_dockerfile)
        inherited_base_env: dict[str, str] = {}
        if packet_mode:
            inherited_base_env = prepare_packet_dependency_base_image(
                docker, selected_base_image, lock_digest=dependency_lock_digest,
                cwd=ROOT, env=docker_env, receipt=receipt)
        else:
            if dependency_profile:
                prepare_dependency_base_image(
                    docker, selected_base_image, lock_digest=dependency_lock_digest,
                    cwd=ROOT, env=docker_env, receipt=receipt)
            else:
                base_image_present, base_inspect_seconds = _base_image_cache_presence(
                    docker, selected_base_image, cwd=ROOT, env=docker_env)
                receipt["image_measurements"] = {
                    "base_image_present_before_build": base_image_present,
                    "base_image_inspect_seconds": base_inspect_seconds,
                    "compose_build_seconds": 0.0,
                    "built_image_bytes": None,
                }
        build_started = time.monotonic()
        try:
            build_result = _docker_exec_capture(
                [docker, "compose", *compose_args, "-p", project, "build", "application"],
                cwd=ROOT, env=docker_env, timeout=300)
        finally:
            receipt["image_measurements"]["compose_build_seconds"] = round(time.monotonic() - build_started, 3)
        if dependency_profile:
            receipt["application_image_build"] = {
                "status": "passed" if build_result["exit_code"] == 0 else "failed",
                "exit_code": build_result["exit_code"],
                "stderr": build_result["stderr"],
            }
        if build_result["exit_code"] != 0:
            detail = ("; bounded stderr: " + build_result["stderr"][:2048]) if dependency_profile else ""
            raise NotRun(f"acceptance application image build failed (exit_code={build_result['exit_code']}){detail}")
        if dependency_profile:
            record_docker_root_sample(
                receipt["image_measurements"], "after_build", docker=docker,
                cwd=ROOT, env=docker_env,
                minimum_free=DOCKER_ROOT_AFTER_BUILD_MIN_FREE_BYTES)
        image_raw = _docker_json([docker, "image", "inspect", f"fwrouter-acceptance:{run_id}"], cwd=ROOT, env=docker_env)
        if not isinstance(image_raw, list) or len(image_raw) != 1:
            raise NotRun("acceptance image inspect failed")
        receipt["image_measurements"]["built_image_bytes"] = image_raw[0].get("Size")
        if not valid_image_measurements(receipt["image_measurements"]):
            raise NotRun("bounded image measurements are invalid")
        image_labels = image_raw[0].get("Config", {}).get("Labels", {})
        image_id = image_raw[0].get("Id")
        if (image_labels.get(OWNER_LABEL) != OWNER_VALUE or image_labels.get(RUN_LABEL) != run_id
                or image_labels.get("org.opencontainers.image.revision") != receipt["source_revision"] or not image_id):
            raise NotRun("built image lacks acceptance ownership label")
        if (dependency_profile
                and image_labels.get("io.fwrouter.acceptance.dependencies.image") != selected_base_image):
            raise NotRun("application image does not identify the locked dependency base")
        if image_raw[0].get("Architecture") != "amd64" or image_raw[0].get("Os") != "linux":
            raise NotRun("acceptance image must be Linux amd64")
        roles = ("application", "lanclient", "endpoint") if packet_mode else ("application",)
        runtime_creation_attempted = True
        receipt["runtime_creation_attempted"] = True
        subprocess.run([docker, "compose", *compose_args, "-p", project, "create", *roles],
                       cwd=ROOT, env=docker_env, check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        role_ids: dict[str, str] = {}
        packet_container_ids = role_ids if packet_mode else {}
        for role in roles:
            role_key = "router" if role == "application" else "client" if role == "lanclient" else "endpoint"
            role_ids[role_key] = _docker_text(
                compose_service_lookup_argv(docker, compose_args, project, role),
                cwd=ROOT, env=docker_env)
        container_id = role_ids["router"]
        if not re.fullmatch(r"[0-9a-f]{64}", container_id or ""):
            raise NotRun("could not resolve exact created container identity")
        if packet_mode and (set(role_ids) != {"router", "client", "endpoint"}
                            or any(not re.fullmatch(r"[0-9a-f]{64}", item or "") for item in role_ids.values())
                            or len(set(role_ids.values())) != 3):
            raise NotRun("could not resolve three distinct exact packet-role container identities")
        if packet_mode:
            for name in ("lan", "wan"):
                rows = _docker_json(packet_network_inspect_argv(docker, project, name),
                                    cwd=ROOT, env=docker_env)
                if not isinstance(rows, list) or len(rows) != 1:
                    raise NotRun("packet network inspect returned an unexpected result")
                validate_packet_network_inspect(rows[0], project=project, run_id=run_id, network_name=name)
                packet_network_ids[name] = rows[0].get("Id")
            if (set(packet_network_ids) != {"lan", "wan"}
                    or any(not value for value in packet_network_ids.values())
                    or len(set(packet_network_ids.values())) != 2):
                raise NotRun("packet Compose did not create exactly two distinct owned networks")
            confinement_rows = {}
            for role, identifier in packet_container_ids.items():
                inspected = _docker_json([docker, "inspect", identifier], cwd=ROOT, env=docker_env)
                if not isinstance(inspected, list) or len(inspected) != 1:
                    raise NotRun("packet container inspect returned an unexpected result")
                validate_packet_container_inspect(inspected[0], project=project, run_id=run_id,
                    image_id=image_id, role=role, profile_path=packet_profile_paths[role],
                    inherited_base_env=inherited_base_env)
                confinement_rows[role] = stopped_container_confinement_summary(inspected[0])
            receipt["stopped_container_confinement"] = confinement_rows
            receipt["container_confinement"] = "passed"
        else:
            network_raw = _docker_json(
                [docker, "network", "inspect", f"{project}_isolated"], cwd=ROOT, env=docker_env)
            if not isinstance(network_raw, list) or len(network_raw) != 1:
                raise NotRun("network inspect returned an unexpected result")
            validate_network_inspect(network_raw[0], project=project, run_id=run_id, container_id=container_id)
            network_id = network_raw[0].get("Id")
            if not network_id:
                raise NotRun("network inspect omitted owned network id")
            inspected = _docker_json([docker, "inspect", container_id], cwd=ROOT, env=docker_env)
            if not isinstance(inspected, list) or len(inspected) != 1:
                raise NotRun("container inspect returned an unexpected result")
            confinement = stopped_container_confinement_summary(inspected[0])
            receipt["stopped_container_confinement"] = confinement
            try:
                validate_container_inspect(inspected[0], project=project, run_id=run_id, profile_path=profile_path,
                                           image_id=image_id, kernel_preflight=kernel_profile)
            except NotRun as exc:
                confinement["validator_result"] = "rejected"
                confinement["validator_reason"] = str(exc)[:192]
                raise
            confinement["validator_result"] = "accepted"
            network_raw = _docker_json([docker, "network", "inspect", network_id], cwd=ROOT, env=docker_env)
            if not isinstance(network_raw, list) or len(network_raw) != 1:
                raise NotRun("network inspect returned an unexpected result")
            validate_network_inspect(network_raw[0], project=project, run_id=run_id, container_id=container_id)
            receipt["container_confinement"] = "passed"
        subprocess.run([docker, "compose", *compose_args, "-p", project, "start", *roles],
                       cwd=ROOT, env=docker_env, check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if packet_mode:
            for name, network_id_value in packet_network_ids.items():
                rows = _docker_json([docker, "network", "inspect", network_id_value], cwd=ROOT, env=docker_env)
                expected = {packet_container_ids["router"], packet_container_ids["client"]} if name == "lan" else {
                    packet_container_ids["router"], packet_container_ids["endpoint"]}
                if not isinstance(rows, list) or len(rows) != 1:
                    raise NotRun("started packet network inspect returned an unexpected result")
                validate_packet_network_inspect(rows[0], project=project, run_id=run_id,
                                                network_name=name, attached_ids=expected)
            for role, identifier in packet_container_ids.items():
                inspected = _docker_json([docker, "inspect", identifier], cwd=ROOT, env=docker_env)
                if not isinstance(inspected, list) or len(inspected) != 1:
                    raise NotRun("started packet container inspect returned an unexpected result")
                validate_packet_container_inspect(inspected[0], project=project, run_id=run_id,
                    image_id=image_id, role=role, profile_path=packet_profile_paths[role],
                    inherited_base_env=inherited_base_env, require_networks=True)
            expected_tmpfs_sizes = {"router": 512 * 1024 ** 2, "client": 32 * 1024 ** 2,
                                   "endpoint": 64 * 1024 ** 2}
            tmpfs_readbacks = {}
            for role, identifier in packet_container_ids.items():
                raw_mount = _docker_exec_small(
                    [docker, "exec", identifier, "python", "-c", packet_tmpfs_mount_probe_code(), role],
                    cwd=ROOT, env=docker_env, stage="packet_tmpfs_mount_readback", role=role)
                try:
                    mount_result = json.loads(raw_mount)
                except json.JSONDecodeError as exc:
                    raise NotRun("packet role tmpfs mount readback is not valid bounded JSON") from exc
                expected_flags = sorted({"mode=1777", "noexec", "nodev", "nosuid", "rw"})
                if (not isinstance(mount_result, dict)
                        or set(mount_result) != {"status", "role", "size_bytes", "flags",
                                                 "tmp_directory_uid", "tmp_directory_gid", "tmp_directory_mode"}
                        or mount_result.get("status") != "passed" or mount_result.get("role") != role
                        or mount_result.get("size_bytes") != expected_tmpfs_sizes[role]
                        or mount_result.get("flags") != expected_flags
                        or mount_result.get("tmp_directory_uid") != 0
                        or mount_result.get("tmp_directory_gid") != 0
                        or mount_result.get("tmp_directory_mode") != 0o1777):
                    raise NotRun("packet role /tmp mount does not match exact in-namespace policy")
                tmpfs_readbacks[role] = mount_result
            receipt["packet_tmpfs_mount_readback"] = tmpfs_readbacks
            receipt["packet_topology"] = packet_namespace_setup(docker, packet_container_ids, cwd=ROOT, env=docker_env)
            router_interfaces = receipt["packet_topology"]["roles"]["router"]["interfaces"]
            guard = _docker_exec_capture(
                [docker, "exec", packet_container_ids["router"], "python", "-c",
                 packet_router_guard_setup_code(router_interfaces["lan"], router_interfaces["wan"])],
                cwd=ROOT, env=docker_env, timeout=30)
            try:
                guard_result = json.loads(guard.get("stdout", ""))
            except json.JSONDecodeError:
                guard_result = {}
            if guard["exit_code"] != 0 or guard_result.get("status") != "passed":
                raise NotRun("closed router packet namespace guard did not install and verify")
            receipt["packet_router_guard"] = guard_result
        else:
            network_raw = _docker_json([docker, "network", "inspect", network_id], cwd=ROOT, env=docker_env)
            if not isinstance(network_raw, list) or len(network_raw) != 1:
                raise NotRun("started network inspect returned an unexpected result")
            validate_network_inspect(network_raw[0], project=project, run_id=run_id,
                                     container_id=container_id, require_container_attached=True)
        preflight = _docker_exec_small(
            [docker, "exec", container_id, "python", "-c", runtime_preflight_code()],
            cwd=ROOT, env=docker_env, stage="container_runtime_profile_preflight",
            role="router" if packet_mode else "application")
        preflight_result = json.loads(preflight)
        if preflight_result.get("status") != "passed" or preflight_result.get("profile_nonce") != run_id:
            raise NotRun("pre-import container runtime profile check did not pass")
        receipt["runtime_preflight"] = "passed"
        prep = [docker, "exec", container_id, "python", "-c",
                "from pathlib import Path; Path('/tmp/fwrouter-receipts').mkdir(mode=0o700, parents=True, exist_ok=True)"]
        subprocess.run(prep, cwd=ROOT, env=docker_env, check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        junit_in = "/tmp/fwrouter-receipts/application-acceptance.xml"
        if kernel_profile:
            kernel_path = artifact_dir / "kernel-preflight.json"
            command = _docker_exec_capture(
                [docker, "exec", container_id, "python", "-c", kernel_preflight_code()],
                cwd=ROOT, env=docker_env, timeout=60)
            try:
                kernel_result = json.loads(command.get("stdout", ""))
            except json.JSONDecodeError:
                kernel_result = {"schema": "fwrouter-kernel-preflight/v1", "status": "failed",
                                 "exit_code": command.get("exit_code"),
                                 "stderr": command.get("stderr", "")[:2048]}
            kernel_path.write_text(json.dumps(kernel_result, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            receipt["kernel_preflight"] = kernel_result
            receipt["artifacts"]["kernel_preflight"] = str(kernel_path)
            if command["exit_code"] != 0 or kernel_result.get("status") != "passed":
                raise NotRun("kernel primitive preflight failed before application acceptance")
            if kernel_preflight:
                receipt["tests"] = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0,
                                    "nodeids": [], "node_status": {}}
                receipt["profile"] = profile
                receipt["image_id"] = image_id
                receipt["container_id"] = container_id
                receipt["network_id"] = network_id
                receipt["report_path"] = str(report_path)
                receipt["status"] = "passed"
                _write_receipt(report_path, receipt)
                return receipt
        if packet_mode:
            for role in ("client", "endpoint"):
                result = subprocess.run([docker, "exec", "-d", packet_container_ids[role], "python",
                                        "-c", packet_fixture_supervisor_code(role)],
                                       cwd=ROOT, env=docker_env, capture_output=True, timeout=15, check=False)
                if result.returncode or len(result.stdout) > 1024 or len(result.stderr) > 1024:
                    receipt.setdefault("packet_role_start", {})[role] = {
                        "status": "failed", "docker_exec_exit_code": result.returncode,
                        "stderr": _redact_public(result.stderr, limit=1024)}
                    raise NotRun(f"owned {role} packet fixture supervisor did not start")
            readiness = _docker_exec_capture(
                [docker, "exec", container_id, "python", "-c", packet_role_readiness_code()],
                cwd=ROOT, env=docker_env, timeout=20)
            try:
                readiness_result = json.loads(readiness.get("stdout", ""))
            except json.JSONDecodeError:
                readiness_result = {"status": "invalid_readiness_receipt"}
            receipt["packet_role_readiness"] = readiness_result
            if readiness["exit_code"] != 0 or readiness_result.get("status") != "passed":
                role_diagnostics = {}
                for role in ("client", "endpoint"):
                    identifier = packet_container_ids[role]
                    observed = _docker_exec_capture(
                        [docker, "exec", identifier, "python", "-c", packet_role_diagnostics_code(role)],
                        cwd=ROOT, env=docker_env, timeout=10)
                    try:
                        value = json.loads(observed.get("stdout", ""))
                    except json.JSONDecodeError:
                        value = {"role": role, "readback": "invalid"}
                    if isinstance(value, dict):
                        if isinstance(value.get("stderr"), dict) and isinstance(value["stderr"].get("data"), str):
                            value["stderr"]["data"] = _redact_public(value["stderr"]["data"],
                                                                      limit=PACKET_ROLE_DIAGNOSTIC_LIMIT)
                        value["readback_exit_code"] = observed["exit_code"]
                    role_diagnostics[role] = value
                receipt["packet_role_diagnostics"] = role_diagnostics
                raise NotRun("fixed packet role services failed bounded readiness; see packet role diagnostics")
            wan_interface = receipt["packet_topology"]["roles"]["router"]["interfaces"]["wan"]
            evidence_setup = "import os,pathlib; p=pathlib.Path('/tmp/fwrouter-packet-evidence'); p.mkdir(mode=0o700); os.chmod(p,0o700)"
            setup = _docker_exec_capture([docker, "exec", container_id, "python", "-c", evidence_setup],
                                         cwd=ROOT, env=docker_env, timeout=10)
            if setup["exit_code"] != 0:
                raise NotRun("owned packet evidence directory could not be created")
            capture = _docker_exec_capture([docker, "exec", container_id, "python", "-c",
                                            packet_capture_start_code(), wan_interface],
                                           cwd=ROOT, env=docker_env, timeout=15)
            try:
                capture_result = json.loads(capture.get("stdout", ""))
            except json.JSONDecodeError:
                capture_result = {"status": "invalid_receipt"}
            if not isinstance(capture_result, dict):
                capture_result = {"status": "invalid_receipt"}
            capture_result["launcher_exit_code"] = capture["exit_code"]
            capture_result["launcher_stderr"] = _redact_public(capture.get("stderr", ""), limit=1024)
            receipt["packet_capture_runtime"] = capture_result
            packet_capture_started = capture_result.get("status") == "started"
            if (capture["exit_code"] != 0 or capture_result.get("status") != "started"
                    or capture_result.get("tcp_snaplen") != 54 or capture_result.get("udp_snaplen") != 42
                    or capture_result.get("packet_limit_per_capture") != PACKET_CAPTURE_LIMIT):
                raise NotRun("bounded header-only packet captures did not start")
        if suite in _DIAGNOSTIC_SUITES or suite == "functional-ordinary":
            if suite == "xray-diagnostic":
                cli = _docker_exec_capture([docker, "exec", container_id, "/opt/fwrouter-test/bin/xray",
                                            "run", "-test", "-config",
                                            "/workspace/tests/application_acceptance/fixtures/xray.initial.json"],
                                           cwd=ROOT, env=docker_env, timeout=20)
                cli = {"schema": "fwrouter-native-cli-preflight/v1", "source_revision": receipt["source_revision"],
                       "plan_digest": receipt["plan_digest"], "suite_nonce": run_id,
                       "xray_sha256": binaries["xray"]["sha256"], **cli}
                (artifact_dir / "native-cli-preflight.json").write_text(
                    json.dumps(cli, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                if cli["exit_code"] != 0:
                    raise NotRun("pinned Xray baseline config CLI preflight failed")
            command = [docker, "exec", "--env", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
                       "--env", "PYTHONDONTWRITEBYTECODE=1", container_id,
                       "python", "-m", "pytest", "-p", "no:cacheprovider",
                       f"--junitxml={junit_in}", "-q", *sorted(expected_acceptance_nodeids(suite))]
        else:
            marker = "l7" if suite == "recovery" else "not l7"
            command = [docker, "exec", "--env", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
                       "--env", "PYTHONDONTWRITEBYTECODE=1", container_id,
                       "python", "-m", "pytest", "-p", "no:cacheprovider",
                       f"--junitxml={junit_in}", "-m", marker,
                       *sorted(expected_acceptance_nodeids(suite)), "-q"]
        command_env = dict(docker_env)
        command_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        command_env["PYTHONDONTWRITEBYTECODE"] = "1"
        code, _, elapsed = _run_acceptance_tests(command, cwd=ROOT, env=command_env, output_path=output_host)
        if dependency_profile:
            record_docker_root_sample(
                receipt["image_measurements"], "after_tests", docker=docker,
                cwd=ROOT, env=docker_env,
                minimum_free=DOCKER_ROOT_AFTER_RUN_MIN_FREE_BYTES)
        receipt.update({"pytest_exit_code": code, "pytest_elapsed_seconds": elapsed,
                        "pytest_output_bytes": output_host.stat().st_size})
        copy_result = _docker_copy_capture(docker, container_id, junit_in, junit_host, env=docker_env)
        (artifact_dir / "junit-export.json").write_text(json.dumps(copy_result, sort_keys=True, indent=2) + "\n")
        if not copy_result["copied"]:
            _write_emergency_junit(junit_host, "JUnit export failed: " + copy_result.get("stderr", "docker cp failed"))
        else:
            _redact_junit_file(junit_host)
        try:
            receipt["tests"] = validate_junit(junit_host, suite)
        except NotRun as exc:
            receipt["tests"] = {"contract_error": _redact_public(str(exc), limit=2048)}
        receipt["profile_sha256"] = hashlib.sha256(profile_path.read_bytes()).hexdigest()
        suite_receipt_path = artifact_dir / "application-acceptance-receipt.json"
        app_receipt_copy = _docker_copy_capture(docker, container_id,
            "/tmp/fwrouter-receipts/application-acceptance.json", suite_receipt_path, env=docker_env)
        (artifact_dir / "application-receipt-export.json").write_text(
            json.dumps(app_receipt_copy, sort_keys=True, indent=2) + "\n")
        if not app_receipt_copy["copied"]:
            receipt["application_receipt_export_error"] = _redact_public(
                app_receipt_copy.get("stderr", "docker cp failed"), limit=2048)
            raise NotRun("application receipt export failed")
        if suite_receipt_path.is_symlink() or suite_receipt_path.stat().st_size > MAX_RECEIPT_BYTES:
            raise NotRun("application suite receipt is not a bounded regular file")
        suite_receipt = json.loads(suite_receipt_path.read_text(encoding="utf-8"))
        validate_application_receipt_scope(suite_receipt, profile)
        if (suite_receipt.get("schema") != "fwrouter-application-acceptance-receipt/v2"
                or suite_receipt.get("source_revision") != receipt["source_revision"]
                or suite_receipt.get("plan_digest") != receipt["plan_digest"]
                or suite_receipt.get("profile_sha256") != receipt["profile_sha256"]
                or suite_receipt.get("suite_nonce") != run_id
                or not isinstance(suite_receipt.get("tests"), list)):
            raise NotRun("application suite receipt did not match this run's source/profile/nonce")
        if "nodeids" in receipt["tests"]:
            validate_suite_node_receipt(suite_receipt["tests"], suite, receipt["tests"]["nodeids"])
        receipt["application_receipt"] = suite_receipt
        receipt["artifacts"] = {"directory": str(artifact_dir),
                                "report": str(report_path), "junit": str(junit_host),
                                "pytest_log": str(output_host),
                                "profile": str(artifact_dir / "profile.json"),
                                "application_receipt": str(suite_receipt_path),
                                "native_cli_preflight": str(artifact_dir / "native-cli-preflight.json"),
                                "native_diagnostics": str(artifact_dir / "native-process-diagnostics.json"),
                                "worker_logs": str(artifact_dir / "worker-service-logs.json"),
                                "startup_observations": str(artifact_dir / "startup-observations.json"),
                                "kernel_preflight": str(artifact_dir / "kernel-preflight.json"),
                                "state_summary": str(artifact_dir / "state-snapshot.json"),
                                "compose_logs": str(artifact_dir / "compose-logs.txt")}
        if packet_mode:
            receipt["artifacts"].update({
                "packet_host_preflight": str(artifact_dir / "packet-host-preflight.json"),
                "router_profile": str(artifact_dir / "profile.json"),
                "client_profile": str(artifact_dir / "client-profile.json"),
                "endpoint_profile": str(artifact_dir / "endpoint-profile.json"),
                "packet_role_logs": str(artifact_dir / "packet-role-logs.json"),
                "tcp_capture": str(artifact_dir / "packet-tcp.pcap"),
                "udp_capture": str(artifact_dir / "packet-udp.pcap"),
            })
        if kernel_preflight:
            pass
        elif code == 0 and receipt["tests"]["failures"] == 0 and receipt["tests"]["errors"] == 0 and receipt["tests"]["skipped"] == 0:
            receipt["status"] = "partial" if receipt["tests"]["skipped"] else "passed"
        else:
            receipt["status"] = "failed"
        receipt["profile"] = profile
        receipt["image_id"] = image_id
        receipt["container_id"] = container_id
        receipt["network_id"] = network_id
        receipt["report_path"] = str(report_path)
        _write_receipt(report_path, receipt)
    except (NotRun, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        receipt["reason"] = str(exc)[:2048]
        receipt["status"] = "NOTRUN" if container_id is None else "failed"
        receipt["report_path"] = str(report_path)
        if not report_path.exists():
            _write_receipt(report_path, receipt)
    finally:
        if packet_mode and container_id and packet_capture_started:
            stopped = _docker_exec_capture([docker, "exec", container_id, "python", "-c",
                                            packet_capture_stop_code()],
                                           cwd=ROOT, env=docker_env, timeout=15)
            try:
                stop_result = json.loads(stopped.get("stdout", ""))
            except json.JSONDecodeError:
                stop_result = {}
            if stopped["exit_code"] != 0 or stop_result.get("status") != "stopped":
                mark_cleanup_unconfirmed(receipt, "packet captures")
                receipt["packet_capture_stop"] = {"status": "unconfirmed"}
            else:
                receipt["packet_capture_stop"] = stop_result
            capture_exports = {}
            for name, protocol, snaplen, destinations in packet_capture_allowed_destinations():
                destination = artifact_dir / f"packet-{name}.pcap"
                if stopped["exit_code"] != 0 or stop_result.get("status") != "stopped":
                    capture_exports[name] = {"copied": False, "reason": "capture stop unconfirmed"}
                    continue
                quarantine = root / f"packet-{name}.pcap.quarantine"
                capture_exports[name] = export_validated_packet_capture(
                    lambda source, target: _docker_copy_capture(
                        docker, container_id, source, target, env=docker_env),
                    f"/tmp/fwrouter-packet-evidence/{name}.pcap", quarantine, destination,
                    owned_root=root, artifact_root=artifact_dir, protocol=protocol, snaplen=snaplen,
                    allowed_destinations=destinations, receipt=receipt, name=name)
            receipt["packet_capture_exports"] = capture_exports
        if container_id:
            # Save bounded runtime/service output and in-container diagnostic receipts
            # before deleting the exact owned container. Export statuses remain visible.
            if packet_mode:
                role_logs = {}
                for role, identifier in packet_container_ids.items():
                    logs = _docker_exec_capture([docker, "logs", "--timestamps", identifier],
                                                cwd=ROOT, env=docker_env, timeout=20)
                    diagnostic_value = {"role": role, "state": "not_fixture_role"}
                    if role in {"client", "endpoint"}:
                        diagnostics = _docker_exec_capture(
                            [docker, "exec", identifier, "python", "-c", packet_role_diagnostics_code(role)],
                            cwd=ROOT, env=docker_env, timeout=10)
                        try:
                            diagnostic_value = json.loads(diagnostics.get("stdout", ""))
                        except json.JSONDecodeError:
                            diagnostic_value = {"role": role, "readback": "invalid"}
                        if isinstance(diagnostic_value, dict):
                            if (isinstance(diagnostic_value.get("stderr"), dict)
                                    and isinstance(diagnostic_value["stderr"].get("data"), str)):
                                diagnostic_value["stderr"]["data"] = _redact_public(
                                    diagnostic_value["stderr"]["data"], limit=PACKET_ROLE_DIAGNOSTIC_LIMIT)
                            diagnostic_value["readback_exit_code"] = diagnostics["exit_code"]
                    role_logs[role] = {
                        "docker_logs_exit_code": logs["exit_code"],
                        "docker_logs": _redact_public(logs.get("stdout", "") + "\n" +
                                                       logs.get("stderr", ""), limit=4096),
                        "fixture_diagnostics": diagnostic_value,
                    }
                (artifact_dir / "packet-role-logs.json").write_text(
                    json.dumps(role_logs, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            else:
                logs = _docker_exec_capture([docker, "compose", *compose_args, "-p", project,
                                             "logs", "--no-color", "--timestamps", "application"],
                                            cwd=ROOT, env=docker_env, timeout=20)
                (artifact_dir / "compose-logs.txt").write_text(
                    _redact_public(logs.get("stdout", "") + "\n" + logs.get("stderr", ""), limit=64 * 1024),
                    encoding="utf-8")
            exports = {}
            for source, filename in (
                ("/tmp/fwrouter-receipts/native-process-diagnostics.json", "native-process-diagnostics.json"),
                ("/tmp/fwrouter-receipts/worker-service-logs.json", "worker-service-logs.json"),
                ("/tmp/fwrouter-receipts/startup-observations.json", "startup-observations.json"),
                ("/tmp/fwrouter-receipts/state-snapshot.json", "state-snapshot.json"),
                ("/tmp/fwrouter-receipts/runtime-scale-metrics.json", "runtime-scale-metrics.json"),
            ):
                result = _docker_copy_capture(docker, container_id, source, artifact_dir / filename, env=docker_env)
                exports[filename] = result
            attach_startup_failure_diagnostic(receipt, artifact_dir / "runtime-scale-metrics.json")
            (artifact_dir / "diagnostic-export.json").write_text(
                json.dumps(exports, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        # Every cleanup target is resolved by exact ID and ownership labels.
        # No `compose down`, global prune, or project-name-only deletion.
        cleanup_container_ids = dict(packet_container_ids) if packet_mode else ({"router": container_id} if container_id else {})
        discover_packet_roles, cleanup_network_names = runtime_cleanup_plan(
            creation_attempted=runtime_creation_attempted, packet_mode=packet_mode, network_id=network_id)
        if discover_packet_roles:
            for role, service_name in (("router", "application"), ("client", "lanclient"), ("endpoint", "endpoint")):
                try:
                    discovered = _docker_text(
                        compose_service_lookup_argv(docker, compose_args, project, service_name),
                        cwd=ROOT, env=docker_env)
                    if discovered:
                        if not re.fullmatch(r"[0-9a-f]{64}", discovered):
                            raise NotRun("packet cleanup discovery returned an invalid container identity")
                        cleanup_container_ids[role] = discovered
                except (NotRun, OSError, subprocess.SubprocessError):
                    mark_cleanup_unconfirmed(receipt, f"container-discovery:{role}")
        for role, cleanup_id in cleanup_container_ids.items():
            if not isinstance(cleanup_id, str) or not re.fullmatch(r"[0-9a-f]{64}", cleanup_id):
                continue
            try:
                try:
                    inspected = _docker_json([docker, "inspect", cleanup_id], cwd=ROOT, env=docker_env)
                except NotRun:
                    if _docker_id_present("container", cleanup_id, cwd=ROOT, env=docker_env):
                        raise NotRun("container inspect failed while the resource still exists")
                    inspected = []
                if inspected:
                    if not isinstance(inspected, list) or len(inspected) != 1:
                        raise NotRun("container cleanup inspect returned an unexpected shape")
                    labels = inspected[0].get("Config", {}).get("Labels", {})
                    if (labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id
                            or labels.get("com.docker.compose.project") != project):
                        raise NotRun("container cleanup ownership labels do not match this run")
                    subprocess.run([docker, "rm", "-f", cleanup_id], cwd=ROOT, env=docker_env,
                                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if _docker_id_present("container", cleanup_id, cwd=ROOT, env=docker_env):
                        raise NotRun("container remains after owned-resource removal")
            except (NotRun, OSError, subprocess.SubprocessError):
                mark_cleanup_unconfirmed(receipt, f"container:{role}")
        for network_name in sorted(cleanup_network_names):
            try:
                cleanup_id = packet_network_ids.get(network_name) if packet_mode else network_id
                inspect_target = cleanup_id or f"{project}_{network_name}"
                raw = _docker_json([docker, "network", "inspect", inspect_target], cwd=ROOT, env=docker_env)
                if not isinstance(raw, list) or len(raw) != 1:
                    raise NotRun("network cleanup inspect returned an unexpected shape")
                if packet_mode:
                    validate_packet_network_inspect(raw[0], project=project, run_id=run_id,
                                                    network_name=network_name, attached_ids=set())
                else:
                    validate_network_inspect(raw[0], project=project, run_id=run_id)
                cleanup_id = raw[0].get("Id")
                if not isinstance(cleanup_id, str) or not cleanup_id:
                    raise NotRun("owned network identity is missing during cleanup")
                subprocess.run([docker, "network", "rm", cleanup_id], cwd=ROOT, env=docker_env,
                               check=True, timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if _docker_id_present("network", cleanup_id, cwd=ROOT, env=docker_env):
                    raise NotRun("network remains after owned-resource removal")
            except (NotRun, OSError, subprocess.SubprocessError):
                mark_cleanup_unconfirmed(receipt, f"network:{network_name}")
        if image_id:
            try:
                raw = _docker_json([docker, "image", "inspect", image_id], cwd=ROOT, env=docker_env)
                if not isinstance(raw, list) or len(raw) != 1:
                    raise NotRun("image cleanup inspect returned an unexpected shape")
                labels = raw[0].get("Config", {}).get("Labels", {})
                if (labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(RUN_LABEL) != run_id
                        or labels.get("org.opencontainers.image.revision") != receipt["source_revision"]):
                    raise NotRun("image cleanup ownership labels do not match this run")
                subprocess.run([docker, "image", "rm", image_id], cwd=ROOT, env=docker_env,
                               check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (NotRun, OSError, subprocess.SubprocessError):
                mark_cleanup_unconfirmed(receipt, "image")
        if packet_mode and isinstance(receipt.get("packet_host_preflight"), dict):
            try:
                after_host = packet_host_preflight()
                after_path = artifact_dir / "packet-host-post-cleanup.json"
                after_path.write_text(json.dumps(after_host, sort_keys=True, indent=2) + "\n", encoding="utf-8")
                receipt["packet_host_post_cleanup"] = after_host
                before_host = receipt["packet_host_preflight"]
                for key in ("host_netns_inode_sha256", "route_snapshot_sha256", "firewall_snapshot_sha256",
                            "route_count", "firewall_object_count"):
                    if after_host.get(key) != before_host.get(key):
                        raise NotRun("host route/firewall snapshot changed after packet resource cleanup")
                receipt["artifacts"]["packet_host_post_cleanup"] = str(after_path)
            except (NotRun, OSError, subprocess.SubprocessError, ValueError) as exc:
                receipt["packet_host_post_cleanup_error"] = str(exc)[:512]
                mark_cleanup_unconfirmed(receipt, "host route/firewall snapshot")
        if dependency_profile and isinstance(receipt.get("image_measurements"), dict):
            try:
                record_docker_root_sample(
                    receipt["image_measurements"], "after_cleanup", docker=docker,
                    cwd=ROOT, env=docker_env,
                    minimum_free=DOCKER_ROOT_AFTER_CLEANUP_MIN_FREE_BYTES)
            except (NotRun, OSError, subprocess.SubprocessError):
                receipt["docker_root_measurement"] = "failed"
                if receipt.get("status") in {"passed", "partial"}:
                    receipt["status"] = "failed"
                    receipt["reason"] = "Docker root capacity could not be confirmed after owned cleanup"
        if dependency_profile and receipt.get("status") in {"passed", "partial"}:
            measurements = receipt.get("image_measurements", {})
            if not valid_image_measurements(measurements, require_complete_docker_root=True):
                receipt["status"] = "failed"
                receipt["reason"] = "Docker root capacity measurements are incomplete or invalid"
        any_owned_resources = bool(container_id or network_id or packet_container_ids or packet_network_ids or image_id)
        receipt.setdefault("cleanup", "owned_resources_removed" if any_owned_resources else "no_container_resources_created")
        if receipt.get("status") in {"passed", "partial"} and receipt.get("cleanup") != "owned_resources_removed":
            receipt["status"] = "failed"
            receipt["reason"] = "acceptance passed but owned-resource cleanup was not confirmed"
        temporary_paths = [root, profile_dir]
        cleanup_ok = True
        for temporary_path in temporary_paths:
            try:
                if temporary_path.is_dir() and not temporary_path.is_symlink():
                    shutil.rmtree(temporary_path)
                elif temporary_path.exists() or temporary_path.is_symlink():
                    temporary_path.unlink()
            except OSError:
                cleanup_ok = False
        receipt["temporary_artifacts_removed"] = cleanup_ok
        if not cleanup_ok:
            mark_cleanup_unconfirmed(receipt, "temporary artifacts")
        if report_path.exists():
            _write_receipt(report_path, receipt)
    return receipt


def host_facts() -> dict[str, Any]:
    # Root/production refusal is based on live host facts, never caller labels.
    hostname = os.uname().nodename
    temp = Path(os.environ.get("RUNNER_TEMP", "/nonexistent"))
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", "/nonexistent"))
    return {
        "uid": os.getuid(), "hostname": hostname,
        "workspace_temp_same_device": temp.exists() and workspace.exists() and temp.stat().st_dev == workspace.stat().st_dev,
        "hosted_image_marker": Path("/imagegeneration").is_dir() or Path("/etc/runner-image").is_file(),
    }


def git_files() -> list[str]:
    proc = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, timeout=10, check=True)
    files = [part.decode("utf-8", "strict") for part in proc.stdout.split(b"\0") if part]
    untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=ROOT,
                               capture_output=True, timeout=10, check=True).stdout
    extras = [part.decode("utf-8", "strict") for part in untracked.split(b"\0") if part]
    if extras:
        raise NotRun("untracked files are forbidden in the acceptance build context")
    dirty = subprocess.run(["git", "diff", "--quiet"], cwd=ROOT, check=False).returncode
    cached = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT, check=False).returncode
    if dirty or cached:
        raise NotRun("acceptance requires a clean, committed source revision")
    rejected = [path for path in files if any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in ALLOWED_PREFIXES)
                and not _safe_source(path)]
    if rejected:
        raise NotRun("allowlisted tree contains forbidden environment, credential, DB, log, or archive files")
    return [path for path in files if _safe_source(path)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="execute only after independent hosted qualification")
    def suite_argument(value: str) -> str:
        if value == "functional":
            raise argparse.ArgumentTypeError(
                "'functional' is ambiguous; select functional-ordinary or provider-cohort, or run both as the full profile bundle")
        return value
    parser.add_argument("--suite", type=suite_argument,
                        choices=("functional-ordinary", "recovery", "xray-diagnostic", "provider-diagnostic",
                                 "browser-diagnostic", "provider-cohort", "fence-diagnostic", "target-diagnostic",
                                 "recovery-diagnostic", "reentry-diagnostic", "kernel-preflight",
                                 "kernel-recovery-diagnostic", "packet-diagnostic",
                                 "identity-diagnostic", "runtime-scale-diagnostic",
                                 "final-regressions-diagnostic"),
                        default="functional-ordinary")
    parser.add_argument("--allow-recovery", action="store_true", help="explicitly select release-only L7 recovery tests")
    args = parser.parse_args()
    receipt: dict[str, Any] = {"schema_version": 1, "status": "NOTRUN", "scope": "hosted-native-process"}
    try:
        env = dict(os.environ)
        facts = host_facts()
        reasons = qualify_host(env, facts)
        if reasons:
            raise NotRun("host qualification failed: " + "; ".join(reasons))
        runner_temp = Path(env["RUNNER_TEMP"]).resolve(strict=True)
        binaries = validate_manifest_inputs(env, runner_temp)
        if args.suite == "recovery" and not args.allow_recovery:
            raise NotRun("recovery suite requires --allow-recovery")
        if args.suite != "recovery" and args.allow_recovery:
            raise NotRun("--allow-recovery is valid only with --suite recovery")
        if not args.run:
            receipt.update({"status": "prepared_only", "suite": args.suite,
                            "binary_sha256": {k: v["sha256"] for k, v in binaries.items()},
                            "reason": "container execution requires explicit --run"})
            print(json.dumps(receipt, sort_keys=True))
            return 0
        plan_digest = validate_plan_digest(env.get("FWROUTER_ACCEPTANCE_PLAN_DIGEST", ""))
        receipt["plan_digest"] = plan_digest
        receipt = run_hosted_acceptance(env, facts, suite=args.suite, allow_recovery=args.allow_recovery)
        print(json.dumps(receipt, sort_keys=True))
        return 0 if receipt.get("status") == "passed" else 1
    except (NotRun, KeyError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
        receipt["reason"] = str(exc)[:2048]
        print(json.dumps(receipt, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
