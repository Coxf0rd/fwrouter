from __future__ import annotations

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from fwrouter_api.services import runtime_prewarm
from fwrouter_api.services.application_lifecycle import ApplicationLifecycle, ApplicationLifecycleOperations


def test_ordinary_component_fixture_rejects_incidental_prewarm_thread(monkeypatch) -> None:
    assert runtime_prewarm._PREWARM_RUNNING is True
    thread_constructions: list[object] = []

    def unexpected_thread(*args, **kwargs):
        thread_constructions.append((args, kwargs))
        raise AssertionError("ordinary component tests must not start an incidental prewarm thread")

    monkeypatch.setattr(runtime_prewarm, "Thread", unexpected_thread)

    assert runtime_prewarm.prime_runtime_read_models_async() is False
    assert thread_constructions == []


def test_controlled_prewarm_admits_one_worker_and_rejects_concurrent_request(
    controlled_runtime_prewarm,
    monkeypatch,
) -> None:
    started = Event()
    release = Event()
    calls: list[dict[str, object]] = []

    def blocked_warm(*, include_global_profiles: bool = True) -> None:
        calls.append({"include_global_profiles": include_global_profiles})
        started.set()
        if not release.wait(timeout=4.0):
            raise AssertionError("test did not release the controlled prewarm worker")

    monkeypatch.setattr(runtime_prewarm, "warm_runtime_read_models", blocked_warm)

    try:
        assert runtime_prewarm.prime_runtime_read_models_async(include_global_profiles=False) is True
        assert started.wait(timeout=2.0)
        assert runtime_prewarm.prime_runtime_read_models_async() is False
        assert len(controlled_runtime_prewarm) == 1
    finally:
        release.set()

    controlled_runtime_prewarm[0].join(timeout=5.0)
    assert not controlled_runtime_prewarm[0].is_alive()
    assert calls == [{"include_global_profiles": False}]
    assert runtime_prewarm._PREWARM_RUNNING is False


def test_controlled_prewarm_releases_admission_after_worker_exception(
    controlled_runtime_prewarm,
    monkeypatch,
) -> None:
    calls: list[int] = []

    def warm_with_one_failure(*, include_global_profiles: bool = True) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("synthetic read-model failure")

    monkeypatch.setattr(runtime_prewarm, "warm_runtime_read_models", warm_with_one_failure)

    assert runtime_prewarm.prime_runtime_read_models_async() is True
    controlled_runtime_prewarm[0].join(timeout=5.0)
    assert not controlled_runtime_prewarm[0].is_alive()
    assert len(controlled_runtime_prewarm) == 1
    assert runtime_prewarm._PREWARM_RUNNING is False

    assert runtime_prewarm.prime_runtime_read_models_async() is True
    controlled_runtime_prewarm[1].join(timeout=5.0)
    assert not controlled_runtime_prewarm[1].is_alive()
    assert len(controlled_runtime_prewarm) == 2
    assert runtime_prewarm._PREWARM_RUNNING is False
    assert calls == [1, 1]


def test_warm_runtime_read_models_invokes_each_read_model_once(monkeypatch) -> None:
    from fwrouter_api.services import global_mode_profiles, runtime, system_summary, ui_state

    calls: list[str] = []
    monkeypatch.setattr(runtime, "get_runtime_summary", lambda: calls.append("runtime"))
    monkeypatch.setattr(system_summary, "build_system_summary", lambda: calls.append("system"))
    monkeypatch.setattr(ui_state, "list_ui_clients", lambda: calls.append("clients"))
    monkeypatch.setattr(ui_state, "get_ui_router_summary", lambda: calls.append("router"))

    def unexpected_settings_workspace() -> None:
        raise AssertionError("incidental warm must not call the stateful settings workspace")

    monkeypatch.setattr(ui_state, "get_ui_settings_workspace", unexpected_settings_workspace)
    monkeypatch.setattr(
        global_mode_profiles,
        "compile_all_global_mode_profiles",
        lambda: calls.append("profiles"),
    )

    runtime_prewarm.warm_runtime_read_models(include_global_profiles=True)

    assert calls == ["runtime", "system", "clients", "router", "profiles"]


def test_prewarm_stop_cancels_between_read_model_projections(
    controlled_runtime_prewarm,
    monkeypatch,
) -> None:
    from fwrouter_api.services import global_mode_profiles, runtime, system_summary, ui_state

    entered_projection = Event()
    release_projection = Event()
    calls: list[str] = []

    def blocked_runtime_projection() -> None:
        calls.append("runtime")
        entered_projection.set()
        if not release_projection.wait(timeout=4.0):
            raise AssertionError("test did not release the prewarm projection barrier")

    monkeypatch.setattr(runtime, "get_runtime_summary", blocked_runtime_projection)
    monkeypatch.setattr(system_summary, "build_system_summary", lambda: calls.append("system"))
    monkeypatch.setattr(ui_state, "list_ui_clients", lambda: calls.append("clients"))
    monkeypatch.setattr(ui_state, "get_ui_router_summary", lambda: calls.append("router"))

    def unexpected_settings_workspace() -> None:
        raise AssertionError("incidental warm must not call the stateful settings workspace")

    monkeypatch.setattr(ui_state, "get_ui_settings_workspace", unexpected_settings_workspace)
    monkeypatch.setattr(
        global_mode_profiles,
        "compile_all_global_mode_profiles",
        lambda: calls.append("profiles"),
    )

    try:
        assert runtime_prewarm.prime_runtime_read_models_async(include_global_profiles=True)
        assert entered_projection.wait(timeout=2.0)
        assert runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=0.0) is False
        release_projection.set()
        assert runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=2.0) is True
        assert not controlled_runtime_prewarm[0].is_alive()
        assert calls == ["runtime"]
        assert runtime_prewarm._PREWARM_RUNNING is False
    finally:
        release_projection.set()
        for worker in controlled_runtime_prewarm:
            worker.join(timeout=2.0)
        runtime_prewarm._PREWARM_STOP.clear()


def test_shutdown_closes_prewarm_admission_until_next_lifespan(monkeypatch, controlled_runtime_prewarm) -> None:
    monkeypatch.setattr(runtime_prewarm, "_PREWARM_THREAD", None)
    monkeypatch.setattr(runtime_prewarm, "_PREWARM_RUNNING", False)
    monkeypatch.setattr(runtime_prewarm, "_PREWARM_STOP", Event())
    assert runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=0) is True
    assert runtime_prewarm.prime_runtime_read_models_async() is False
    assert runtime_prewarm.resume_runtime_read_models_prewarm() is True
    assert runtime_prewarm._PREWARM_STOP.is_set() is False


class _InertPrewarmThread:
    def __init__(self, *, target, kwargs, start_error=None, fail_before_start=False, **_):
        self.target = target
        self.kwargs = kwargs
        self.start_error = start_error
        self.fail_before_start = fail_before_start
        self.started = False
        self.alive = False
        self.join_timeouts: list[float] = []

    def start(self) -> None:
        if not self.fail_before_start:
            self.started = self.alive = True
        if self.start_error is not None:
            raise self.start_error

    def is_alive(self) -> bool:
        return self.alive

    def join(self, *, timeout: float) -> None:
        self.join_timeouts.append(timeout)
        assert self.started, "shutdown tried to join an unstarted worker"
        assert not runtime_prewarm._PREWARM_LOCK.locked()

    def finish(self) -> None:
        assert self.alive
        try:
            self.target(**self.kwargs)
        finally:
            self.alive = False


@pytest.mark.no_database_autoinit
@pytest.mark.parametrize("fail_at", ["constructor", "before-start"])
def test_prewarm_start_failure_preserves_lifespan_error(
    monkeypatch, controlled_runtime_prewarm, fail_at,
) -> None:
    failure = RuntimeError("synthetic prewarm launch failure")
    fail_launch = True
    handles: list[_InertPrewarmThread] = []
    calls: list[tuple[str, float]] = []
    lifespan_body: list[bool] = []
    manager = SimpleNamespace(wait_for_idle=lambda *, timeout_seconds: calls.append(("jobs", timeout_seconds)))

    def make_worker(**kwargs):
        if fail_launch and fail_at == "constructor":
            raise failure
        worker = _InertPrewarmThread(
            **kwargs, start_error=failure if fail_launch else None, fail_before_start=fail_launch,
        )
        handles.append(worker)
        return worker

    def stop_prewarm(*, timeout_seconds: float) -> bool:
        calls.append(("prewarm", timeout_seconds))
        return runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=timeout_seconds)

    lifecycle = ApplicationLifecycle(ApplicationLifecycleOperations(
        bootstrap=lambda: {"database_schema": {"ok": True}},
        settings_provider=lambda: SimpleNamespace(paths=SimpleNamespace(
            operational_log_dir="unused-op", technical_log_dir="unused-tech",
        )),
        scrub_logs=lambda _paths: None,
        job_manager_provider=lambda: manager,
        register_extended_handlers=lambda _manager: None,
        start_schedulers=(),
        stop_schedulers=(lambda *, timeout_seconds: calls.append(("scheduler", timeout_seconds)),),
        resume_prewarm=runtime_prewarm.resume_runtime_read_models_prewarm,
        prime_prewarm=runtime_prewarm.prime_runtime_read_models_async,
        stop_prewarm=stop_prewarm,
        monotonic=lambda: 0.0,
    ))

    async def exercise_lifespan() -> None:
        async with lifecycle.run(startup_tasks_enabled=True):
            lifespan_body.append(True)

    with monkeypatch.context() as patch:
        patch.setattr(runtime_prewarm, "_PREWARM_THREAD", None)
        patch.setattr(runtime_prewarm, "_PREWARM_STOP", Event())
        patch.setattr(runtime_prewarm, "Thread", make_worker)
        patch.setattr(runtime_prewarm, "warm_runtime_read_models", lambda **_: None)
        with pytest.raises(RuntimeError) as exc:
            asyncio.run(exercise_lifespan())
        assert exc.value is failure
        assert lifespan_body == []
        assert len(handles) == (0 if fail_at == "constructor" else 1)
        assert all(not worker.started and worker.join_timeouts == [] for worker in handles)
        assert calls == [
            ("scheduler", 0.0), ("prewarm", 0.0),
            ("scheduler", 14.0), ("prewarm", 14.0), ("jobs", 14.0),
        ]
        assert runtime_prewarm._PREWARM_THREAD is None
        assert runtime_prewarm._PREWARM_RUNNING is False
        assert runtime_prewarm._PREWARM_STOP.is_set()
        assert runtime_prewarm.resume_runtime_read_models_prewarm()
        fail_launch = False
        try:
            assert runtime_prewarm.prime_runtime_read_models_async()
        finally:
            for worker in handles:
                if worker.is_alive():
                    worker.finish()
        assert runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=0.0)
        assert runtime_prewarm.resume_runtime_read_models_prewarm()
        assert runtime_prewarm._PREWARM_RUNNING is False
    assert controlled_runtime_prewarm == []


@pytest.mark.no_database_autoinit
def test_prewarm_retains_live_owner_after_start_failure(monkeypatch, controlled_runtime_prewarm) -> None:
    failure = RuntimeError("synthetic prewarm post-start failure")
    handles: list[_InertPrewarmThread] = []
    warm_calls: list[tuple[bool, bool]] = []

    def make_worker(**kwargs):
        worker = _InertPrewarmThread(**kwargs, start_error=failure)
        handles.append(worker)
        return worker

    def inert_warm(*, include_global_profiles: bool) -> None:
        warm_calls.append((include_global_profiles, runtime_prewarm._PREWARM_STOP.is_set()))

    with monkeypatch.context() as patch:
        patch.setattr(runtime_prewarm, "_PREWARM_THREAD", None)
        patch.setattr(runtime_prewarm, "_PREWARM_STOP", Event())
        patch.setattr(runtime_prewarm, "Thread", make_worker)
        patch.setattr(runtime_prewarm, "warm_runtime_read_models", inert_warm)

        try:
            with pytest.raises(RuntimeError) as exc:
                runtime_prewarm.prime_runtime_read_models_async(include_global_profiles=False)
            assert exc.value is failure
            assert runtime_prewarm._PREWARM_STOP.is_set()
            (worker,) = handles
            assert worker.is_alive() and worker.join_timeouts == []
            assert runtime_prewarm._PREWARM_THREAD is worker
            assert runtime_prewarm._PREWARM_RUNNING is True
            assert not runtime_prewarm.prime_runtime_read_models_async()
            assert not runtime_prewarm.resume_runtime_read_models_prewarm()
            assert not runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=0.25)
            assert worker.join_timeouts == [0.25]
            assert runtime_prewarm._PREWARM_THREAD is worker
            assert runtime_prewarm._PREWARM_STOP.is_set()
            assert len(handles) == 1
        finally:
            for worker in handles:
                if worker.is_alive():
                    worker.finish()

        assert warm_calls == [(False, True)]
        assert not worker.is_alive()
        assert runtime_prewarm._PREWARM_RUNNING is False
        assert runtime_prewarm.stop_runtime_read_models_prewarm(timeout_seconds=0.0)
        assert runtime_prewarm.resume_runtime_read_models_prewarm()
        assert not runtime_prewarm._PREWARM_STOP.is_set()
    assert controlled_runtime_prewarm == []
