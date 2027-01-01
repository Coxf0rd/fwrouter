from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from threading import Thread as _PythonThread
from types import SimpleNamespace

if any(name == "fwrouter_api" or name.startswith("fwrouter_api.") for name in sys.modules):
    raise RuntimeError("FWRouter application modules loaded before the test safety bootstrap")
sys.dont_write_bytecode = True

_BOOTSTRAP_SPEC = importlib.util.spec_from_file_location(
    "_fwrouter_test_isolation_bootstrap",
    Path(__file__).with_name("_isolation_bootstrap.py"),
)
assert _BOOTSTRAP_SPEC is not None and _BOOTSTRAP_SPEC.loader is not None
_ISOLATION_BOOTSTRAP = importlib.util.module_from_spec(_BOOTSTRAP_SPEC)
sys.modules[_BOOTSTRAP_SPEC.name] = _ISOLATION_BOOTSTRAP
_BOOTSTRAP_SPEC.loader.exec_module(_ISOLATION_BOOTSTRAP)
_TEST_RUN_ROOT, _TEST_STATE_ROOT = _ISOLATION_BOOTSTRAP.configure_test_process()

import pytest

from fwrouter_api.core.config import Settings, get_settings

# The Pydantic settings class otherwise resolves the deployed absolute dotenv
# file. Set this before importing adapters/facades that instantiate Settings.
Settings.model_config["env_file"] = None
_bootstrap_paths = Settings().paths
assert Settings.model_config.get("env_file") is None
assert _bootstrap_paths.state_dir.resolve() == _TEST_STATE_ROOT.resolve()
assert _bootstrap_paths.run_dir.resolve() == (_TEST_STATE_ROOT / "run").resolve()
assert not _ISOLATION_BOOTSTRAP.path_is_protected(_bootstrap_paths.db_path)
assert not _ISOLATION_BOOTSTRAP.path_is_protected(_bootstrap_paths.run_dir / "xray-writer.lock")

from fwrouter_api.adapters.dataplane import DataplaneOperation, DataplaneResult
from fwrouter_api.adapters.mihomo import MihomoApplyResult, MihomoHealth, MihomoRuntimeState
from fwrouter_api.adapters.xray import NoopXrayAdapter
from fwrouter_api.db.connection import initialize_database
from fwrouter_api.jobs.manager import get_default_job_manager
from fwrouter_api.services.live_probe_cache import clear_live_probe_cache


@pytest.fixture(autouse=True)
def _isolate_dns_fragments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never use installed DNS fragments as test inputs or destinations."""
    from fwrouter_api.services import dnsmasq

    for name in (
        "DNSMASQ_RULES_CONF_PATH", "DNSMASQ_DHCP_DNS_CONF_PATH", "DNSMASQ_IPV6_LAN_CONF_PATH",
        "DNSMASQ_LOCAL_HOSTS_CONF_PATH", "DNSMASQ_EXTERNAL_DNS_CONF_PATH",
    ):
        monkeypatch.setattr(dnsmasq, name, tmp_path / "dnsmasq.d" / getattr(dnsmasq, name).name)


@pytest.fixture(autouse=True)
def _isolate_fixed_maintenance_host_lease(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Retarget host admission before any TestClient/CLI starts.

    Production uses a fixed root independent of Settings/environment. Tests
    substitute module constants only, never disable lease or pending checks.
    """
    from fwrouter_api.services import maintenance_lifecycle_admission
    import os
    import sys

    root = tmp_path / "maintenance-host"
    assert not _ISOLATION_BOOTSTRAP.path_is_protected(root)
    # Patch the shared authority first. Late imports then inherit this owned
    # test root without importing application entrypoints into every test.
    monkeypatch.setattr(maintenance_lifecycle_admission, "DEFAULT_STATE_ROOT", root)
    # Some tests import these entrypoints during collection, before fixtures
    # run. Retarget only modules already loaded; never import them here.
    for module_name in ("fwrouter_api.main", "fwrouter_api.cli", "fwrouter_api_maintenance"):
        module = sys.modules.get(module_name)
        if module is not None and hasattr(module, "DEFAULT_STATE_ROOT"):
            monkeypatch.setattr(module, "DEFAULT_STATE_ROOT", root)
    monkeypatch.setattr(maintenance_lifecycle_admission, "_trusted_uid", os.getuid)


class _TestDataplaneAdapter:
    def check(self, plan):  # noqa: ANN001
        return self._result(plan, operation=DataplaneOperation.CHECK, stage="check")

    def apply(self, plan):  # noqa: ANN001
        return self._result(plan, operation=DataplaneOperation.APPLY, stage="apply")

    def rollback(self, plan):  # noqa: ANN001
        return self._result(plan, operation=DataplaneOperation.ROLLBACK, stage="rollback")

    @staticmethod
    def _result(plan, *, operation: DataplaneOperation, stage: str) -> DataplaneResult:  # noqa: ANN001
        details = {
            "stage": stage,
            "adapter": "pytest-dataplane",
            "owned_table": "inet fwrouter_v2",
            "table_exists": False,
            "required_chains": {
                "prerouting": False,
                "input": False,
                "output": False,
                "forward": False,
                "postrouting": False,
                "fwrouter_classify": False,
                "fwrouter_direct": False,
                "fwrouter_vpn": False,
            },
            "candidate_path": plan.generated_path,
            "manifest_path": plan.manifest_path,
            "artifact_paths": plan.artifact_paths,
            "dataplane_capability": "unavailable",
            "enforcement_level": "not_configured",
            "traffic_enforcement_guaranteed": False,
            "missing_runtime_requirements": ["pytest_live_dataplane_disabled"],
        }
        return DataplaneResult(
            ok=False,
            operation=operation,
            message=f"pytest isolated runtime did not perform dataplane {operation.value}",
            details=details,
        )


def _fake_mihomo_restart(
    *,
    action: str = "restart",
    heartbeat=None,  # noqa: ANN001
) -> dict[str, object]:
    if heartbeat is not None:
        heartbeat()
    return {
        "ok": False,
        "pytest_isolated": True,
        "compose_file": "/tmp/fwrouter-pytest/mihomo/docker-compose.yml",
        "service": "mihomo",
        "action": action,
        "restart": {"ok": False, "returncode": None},
        "status": {"ok": False, "returncode": None},
        "controller_wait": {"ok": False, "attempts": 0},
        "selector_restore": {"ok": False, "pytest_isolated": True},
        "error_code": "PYTEST_RUNTIME_DISABLED",
    }


def _install_no_live_runtime_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    from fwrouter_api.adapters import mihomo as mihomo_adapter

    # The module singleton is created with production absolute config paths at
    # import time. Retarget its file paths and external runtime methods for the
    # ordinary unit-test process; adapter-specific tests instantiate their own
    # adapter and provide an explicit fake transport or temp paths.
    mihomo = mihomo_adapter.DEFAULT_MIHOMO_ADAPTER
    generated = get_settings().paths.generated_dir / "mihomo"
    monkeypatch.setattr(mihomo, "config_path", generated / "config.yaml")
    monkeypatch.setattr(mihomo, "contours_path", generated / "contours.json")
    monkeypatch.setattr(
        mihomo,
        "health",
        lambda: MihomoHealth(
            runtime_state=MihomoRuntimeState.NOT_CONFIGURED,
            message="pytest isolated runtime",
            details={"adapter": "pytest-isolated"},
        ),
    )
    monkeypatch.setattr(mihomo, "list_servers", lambda: [])
    monkeypatch.setattr(mihomo, "get_active_server_id", lambda: None)
    monkeypatch.setattr(mihomo, "check_port", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        mihomo,
        "apply_server_to_selector",
        lambda selector_name, server_id: MihomoApplyResult(
            ok=False,
            message="pytest isolated runtime does not apply selectors",
            error_code="PYTEST_RUNTIME_DISABLED",
        ),
    )

    xray_adapter = NoopXrayAdapter()
    monkeypatch.setattr("fwrouter_api.adapters.xray.DEFAULT_XRAY_ADAPTER", xray_adapter)
    monkeypatch.setattr("fwrouter_api.services.xray.DEFAULT_XRAY_ADAPTER", xray_adapter)
    monkeypatch.setattr("fwrouter_api.services.subject_inventory.DEFAULT_XRAY_ADAPTER", xray_adapter)
    monkeypatch.setattr("fwrouter_api.services.runtime.DEFAULT_XRAY_ADAPTER", xray_adapter)
    monkeypatch.setattr("fwrouter_api.services.xray_status.DEFAULT_XRAY_ADAPTER", xray_adapter)
    monkeypatch.setattr("fwrouter_api.services.xray_runtime_state.DEFAULT_XRAY_ADAPTER", xray_adapter)

    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_runtime.restart_mihomo_container",
        _fake_mihomo_restart,
    )
    monkeypatch.setattr(
        "fwrouter_api.services.mihomo_config.restart_mihomo_container",
        _fake_mihomo_restart,
    )
    monkeypatch.setattr(
        "fwrouter_api.routes.mihomo.restart_mihomo_container",
        _fake_mihomo_restart,
    )


def pytest_configure(config: pytest.Config) -> None:
    configured_basetemp = Path(config.option.basetemp or (_TEST_RUN_ROOT / "pytest-tmp"))
    if not _ISOLATION_BOOTSTRAP.path_is_owned(configured_basetemp):
        raise pytest.UsageError("pytest basetemp must stay under the owned FWRouter test root")
    config.option.basetemp = str(configured_basetemp)
    config.addinivalue_line("markers", "live_dataplane: allow a test to touch live nftables")
    config.addinivalue_line("markers", "destructive: destructive test, disposable staging only")
    config.addinivalue_line("markers", "live: live system test, excluded from routine execution")
    config.addinivalue_line(
        "markers",
        "no_database_autoinit: allow a test to create its own SQLite schema",
    )


def _cleanup_pytest_artifacts() -> None:
    _ISOLATION_BOOTSTRAP.cleanup_owned_root()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    blocked = [
        item.nodeid
        for item in items
        if item.get_closest_marker("live_dataplane")
        or item.get_closest_marker("live")
        or item.get_closest_marker("destructive")
    ]
    if blocked:
        raise pytest.UsageError(
            "live/destructive tests are denied; no verified disposable-staging attestation runner is installed: "
            + ", ".join(blocked)
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    _cleanup_pytest_artifacts()


def pytest_unconfigure(config: pytest.Config) -> None:
    _cleanup_pytest_artifacts()


def _ordinary_component_profile() -> bool:
    """Leave qualified native acceptance scheduling under its real profile."""
    return (
        _ISOLATION_BOOTSTRAP.QUALIFIED_CHILD_PROFILE is None
        and _ISOLATION_BOOTSTRAP.QUALIFIED_DOCKER_XRAY_PROFILE is None
    )


@pytest.fixture(autouse=True)
def isolate_fwrouter_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request: pytest.FixtureRequest):
    from fwrouter_api.services import runtime_prewarm

    ordinary_profile = _ordinary_component_profile()
    if ordinary_profile:
        with runtime_prewarm._PREWARM_LOCK:
            if runtime_prewarm._PREWARM_RUNNING:
                pytest.fail(
                    "unowned FWRouter runtime prewarm was still active before component-test isolation"
                )
            # All import aliases share this admission flag. Holding it busy
            # prevents incidental Apply/UI/startup hooks from starting an
            # asynchronous read-model worker in ordinary component tests.
            monkeypatch.setattr(runtime_prewarm, "_PREWARM_RUNNING", True)
            previous_worker = runtime_prewarm._PREWARM_THREAD

        # _PREWARM_RUNNING is cleared inside the worker's finally block just
        # before Thread.run returns. Reserve admission above, then join that
        # last tail outside the owner lock and recheck it is gone before opening
        # a new disposable test epoch.
        if previous_worker is not None and previous_worker.is_alive():
            previous_worker.join(timeout=5.0)
        if previous_worker is not None and previous_worker.is_alive():
            pytest.fail("runtime prewarm worker outlived its idle admission state")

        with runtime_prewarm._PREWARM_LOCK:
            if runtime_prewarm._PREWARM_THREAD is not previous_worker:
                pytest.fail("runtime prewarm owner changed during test isolation")
            # A prior lifespan may leave cooperative stop set after a normal
            # shutdown. The old handle is now dead; begin a fresh disposable
            # epoch without clearing cancellation for a live worker.
            runtime_prewarm._PREWARM_STOP.clear()
            monkeypatch.setattr(runtime_prewarm, "_PREWARM_RUNNING", True)

    if "live_dataplane" not in request.keywords:
        if not get_default_job_manager().wait_for_idle():
            pytest.fail("prior FWRouter test job manager did not become idle before isolation")
        monkeypatch.setenv("FWROUTER_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("FWROUTER_ENVIRONMENT", "test")
        get_settings.cache_clear()
        clear_live_probe_cache()
        if "no_database_autoinit" not in request.keywords:
            initialize_database()

        _install_no_live_runtime_guards(monkeypatch)
        adapter = _TestDataplaneAdapter()
        monkeypatch.setattr("fwrouter_api.services.apply.DEFAULT_DATAPLANE_ADAPTER", adapter)
        monkeypatch.setattr("fwrouter_api.services.runtime.DEFAULT_DATAPLANE_ADAPTER", adapter)
        monkeypatch.setattr(
        "fwrouter_api.services.apply.probe_live_global_mode",
        lambda: {
                "ok": False,
                "mode": "unknown",
                "selective_default": None,
                "error_code": "PYTEST_RUNTIME_DISABLED",
                "error_message": "pytest isolated runtime does not inspect live dataplane state",
                "raw_chain": None,
                "pytest_isolated": True,
            },
        )

    yield

    if ordinary_profile:
        with runtime_prewarm._PREWARM_LOCK:
            if not runtime_prewarm._PREWARM_RUNNING:
                pytest.fail("ordinary component test unexpectedly changed the prewarm admission guard")
    if not get_default_job_manager().wait_for_idle():
        pytest.fail("FWRouter test job manager did not become idle during teardown")
    get_settings.cache_clear()
    clear_live_probe_cache()


@pytest.fixture
def controlled_runtime_prewarm(monkeypatch: pytest.MonkeyPatch) -> list[_PythonThread]:
    """Opt a lifecycle test into real prewarm threads and join each one on teardown."""
    from fwrouter_api.services import runtime_prewarm

    threads: list[_PythonThread] = []
    original_thread = _PythonThread

    def tracked_thread(*args, **kwargs):
        thread = original_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    with runtime_prewarm._PREWARM_LOCK:
        guarded = runtime_prewarm._PREWARM_RUNNING
        if _ordinary_component_profile() and not guarded:
            pytest.fail("controlled prewarm fixture requires the ordinary component admission guard")
        if not _ordinary_component_profile() and guarded:
            pytest.fail("qualified profile already had an unowned prewarm before lifecycle-test opt-in")
        monkeypatch.setattr(runtime_prewarm, "_PREWARM_RUNNING", False)
    monkeypatch.setattr(runtime_prewarm, "Thread", tracked_thread)

    try:
        yield threads
    finally:
        # Tests release their Event barriers in their own finally blocks. Join
        # before restoring the global admission flag so no worker can escape
        # the owning test's isolation window.
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=5.0)
        alive = [thread.name for thread in threads if thread.is_alive()]
        with runtime_prewarm._PREWARM_LOCK:
            running = runtime_prewarm._PREWARM_RUNNING
            if _ordinary_component_profile():
                monkeypatch.setattr(runtime_prewarm, "_PREWARM_RUNNING", True)
        if alive:
            pytest.fail(f"controlled runtime prewarm threads did not finish within the join bound: {alive!r}")
        if running:
            pytest.fail("controlled runtime prewarm left its admission guard set after worker completion")


@pytest.fixture
def isolated_host_observations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep explicitly selected unit tests independent of live host observations."""
    from fwrouter_api.services import dataplane_global, dnsmasq
    from fwrouter_api.services import external_source_observations
    from fwrouter_api.adapters.scripts import ScriptRunnerError

    monkeypatch.setattr(dnsmasq, "_discover_router_dns_bindings", lambda: [])
    monkeypatch.setattr(dataplane_global, "_discover_local_interface_protected_networks", lambda: ([], []))

    def unavailable_external_source_probe(*_args, **_kwargs):
        raise ScriptRunnerError("isolated unit tests do not execute host observation scripts")

    # Preserve the real unavailable/error projection contract without invoking
    # a host process or inventing healthy external-source observations.
    monkeypatch.setattr(
        external_source_observations,
        "DEFAULT_SCRIPT_RUNNER",
        SimpleNamespace(run=unavailable_external_source_probe),
    )


@pytest.fixture
def unavailable_live_mode_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Represent an unobserved host nftables mode without claiming readiness."""
    monkeypatch.setattr(
        "fwrouter_api.services.dataplane_status.probe_live_global_mode",
        lambda: {
            "ok": False,
            "table_exists": False,
            "mode": "unknown",
            "selective_default": None,
            "error_code": "PYTEST_RUNTIME_DISABLED",
            "error_message": "pytest isolated runtime does not inspect live dataplane state",
            "raw_chain": "",
        },
    )


@pytest.fixture
def mesh_ingress(monkeypatch: pytest.MonkeyPatch):
    """One synthetic ingress, isolated from the machine's private catalog."""
    from fwrouter_api.adapters.external_services import catalog, providers
    from fwrouter_api.services import (
        adapter_catalog, external_provider_registry, modules, subject_inventory,
        subject_taxonomy, ui_state_common,
    )

    contract = {
        "provider": "mesh",
        "module_concept": "mesh",
        "implementation_kind": "mesh",
        "display_label": "Mesh",
        "identity_kind": "provider_ip",
        "subject_type": "external_network_client",
        "ingress_interface": "mesh0",
        "ingress_interface_prefix": "mesh",
        "payload_source_cidr": "100.64.0.0/10",
        "router_dns": True,
        "service_traffic_policy": "direct_immune",
        "location": "host",
        "integration_mode": "command_probe",
        "refresh_mode": "interval",
        "named_counter_prefixes": {"mesh_node_": "mesh-node:", "mesh_": "mesh-node:"},
        "collector_config": {
            "script_id": "mesh_status", "interval_seconds": 3600,
            "timeout_seconds": 20, "apply_traffic": False,
        },
        "runtime_probe": {
            "script_id": "mesh_status", "cache_key": "external_ingress.runtime.mesh",
            "ttl_seconds": 5.0,
        },
        "status_mapping": {
            "self_field": "Self",
            "self_hostname_fields": ("HostName", "DNSName", "Name"),
            "self_address_fields": ("Addresses",),
            "self_identity_fields": ("ID", "NodeID"),
            "self_online_field": "Online",
            "self_state_field": "BackendState",
            "running_state": "Running",
            "peer_collection_fields": ("Peer", "Peers"),
            "peer_identity_fields": ("ID", "NodeID"),
            "peer_name_fields": ("HostName", "DNSName", "Name"),
            "peer_address_fields": ("Addresses",),
            "peer_user_fields": ("User", "UserName"),
            "peer_online_field": "Online",
            "peer_routing_hint_fields": ("through_fwrouter", "fwrouter_routed", "routed_via_server",
                                         "UsesExitNode", "ExitNode", "UsesThisServerAsExit"),
        },
    }
    monkeypatch.setattr(catalog, "EXTERNAL_INGRESS_ADAPTERS", (contract,))
    catalog._validate_catalog()
    registry = catalog.AdapterRegistry((
        *(item for item in catalog.EXTERNAL_REGISTRY.discover() if item.family != "external.ingress"),
        *catalog._provider_manifests("external.ingress", (contract,), "observe"),
    ))
    for target in (catalog, adapter_catalog):
        monkeypatch.setattr(target, "EXTERNAL_REGISTRY", registry)
    for target in (providers, external_provider_registry):
        monkeypatch.setattr(target, "EXTERNAL_INGRESS_PROVIDERS", {"mesh": contract})

    # These materialized views are normally populated once during import.
    for target in (subject_taxonomy, subject_inventory):
        monkeypatch.setattr(target, "EXTERNAL_INGRESS_SUBJECT_TYPES", frozenset({contract["subject_type"]}))
    monkeypatch.setitem(ui_state_common.IMPLEMENTATION_LABELS, "mesh", contract["display_label"])
    monkeypatch.setitem(modules.MODULE_LIFECYCLE_ALLOWED, "mesh", {"none", "external"})
    monkeypatch.setitem(modules.OPTIONAL_MODULE_DEFAULTS, "mesh", {
        "desired_state": "disabled", "lifecycle_mode": "external",
        "runtime_state": "not_configured", "apply_state": "clean",
        "status_text": "External ingress module registered by explicit operation.",
    })
    return contract
