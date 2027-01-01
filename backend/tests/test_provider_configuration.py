from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import sqlite3
from types import SimpleNamespace

import pytest
from _example_provider import provider_catalog as provider_catalog

from fwrouter_api.db import provider_managed as store
from fwrouter_api.db.connection import get_schema_path
from fwrouter_api.services import provider_managed as service
from fwrouter_api.services.provider_adapters import provider_adapter
from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision
from fwrouter_api.routes.subscription import ProviderConfigurationRequest, provider_configuration_endpoint

pytestmark = pytest.mark.usefixtures("provider_catalog")


@pytest.fixture
def db(monkeypatch):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript(get_schema_path().read_text(encoding='utf-8'))
    store.ensure_schema(conn)
    @contextmanager
    def session():
        yield conn
    monkeypatch.setattr(service, 'db_session', session)
    monkeypatch.setattr('fwrouter_api.db.connection.db_session', session)
    monkeypatch.setattr(
        'fwrouter_api.adapters.xray_common.xray_writer_guard',
        lambda timeout_seconds=5.0: nullcontext(),
    )
    monkeypatch.setattr('fwrouter_api.services.subscription._subscription_url_for_source_ref', lambda _: 'https://ordinary.example.test/private-source-token')
    monkeypatch.setattr('fwrouter_api.services.events.write_audit_event', lambda **kw: None)
    return conn


def test_toggle_is_explicit_and_has_no_url_recognition_or_provider_io(db, monkeypatch):
    monkeypatch.setattr(service, 'provider_adapter', lambda *a, **kw: pytest.fail('intent cannot poll provider'))
    dto = service.save_provider_configuration('ordinary', enabled=True)
    assert dto['enabled'] and not dto['configured'] and dto['resource_id'] is None
    assert store.list_bindings(db)[0]['source_ref'] == 'ordinary'
    dto = service.save_provider_configuration('ordinary', enabled=False)
    assert not dto['enabled']
    assert service.fetch_provider_subscription('ordinary') is None


def test_write_only_key_and_replacement_are_scoped(db):
    first = service.save_provider_configuration('a', enabled=True, api_key='secret-a', resource_id=11)
    second = service.save_provider_configuration('b', enabled=True, api_key='secret-b', resource_id=22)
    assert first['configured'] and second['configured']
    assert first['resource_id'] == 11 and second['resource_id'] == 22
    assert 'secret-' not in json.dumps([first,second])
    assert 'api_key' not in repr(ProviderConfigurationRequest(api_key='secret-a'))
    assert 'api_key' not in ProviderConfigurationRequest(api_key='secret-a').model_dump()
    service.save_provider_configuration('a', api_key='replacement-a')
    assert store.get_credential(db, 'a') == 'replacement-a'
    assert store.get_credential(db, 'b') == 'secret-b'
    assert store.get_binding(db, 'a')['resource_id'] == ''
    clients=[]
    factory=lambda key, **kw: clients.append((key,kw)) or SimpleNamespace()
    provider_adapter('example', source_ref='a', client_factory=factory)
    provider_adapter('example', source_ref='b', client_factory=factory)
    assert [key for key,_ in clients] == ['replacement-a','secret-b']


def _saved_provider(db, monkeypatch, *, enabled=True, resource_id=11):
    ref = 'src:' + 'a' * 64
    service.save_provider_configuration(ref, enabled=enabled)
    dto = service.save_provider_configuration(ref, api_key='fixture-a', resource_id=resource_id, protocol='hysteria2')
    if enabled and resource_id is not None:
        store.record_config(db, ref, dto['binding_revision'], {'server_id': 901, 'location_id': 6, 'protocol': 'hysteria2'}, observed_at=90)
        store.record_applied(db, ref, revision=dto['binding_revision'], member_id=901, protocol='hysteria2', applied_at=100)
    service.save_provider_configuration('other', enabled=True, api_key='fixture-b', resource_id=11)
    events, clears = [], []
    monkeypatch.setattr('fwrouter_api.services.events.write_audit_event',
                        lambda **kw: events.append({k: v for k, v in kw.items() if k != 'connection'}))
    monkeypatch.setattr('fwrouter_api.services.live_probe_cache.clear_live_probe_cache', lambda: clears.append(True))
    monkeypatch.setattr(service, 'provider_adapter', lambda *a, **kw: pytest.fail('save must not call provider'))
    return dto, events, clears


@pytest.mark.parametrize('enabled,resource_id,payload', [
    (True, 11, {'provider_id': 'example', 'resource_id': 11}),
    (True, 11, {'provider_id': 'example'}),
    (True, None, {'provider_id': 'example'}),
    (False, 11, {'enabled': False}),
    (True, 11, {'enabled': True, 'provider_id': 'example', 'resource_id': 11,
                'protocol': 'hysteria2', 'allow_automatic_member_switch': False}),
])
def test_repeated_configuration_is_read_only(db, monkeypatch, enabled, resource_id, payload):
    dto, events, clears = _saved_provider(db, monkeypatch, enabled=enabled, resource_id=resource_id)
    before = store.list_bindings(db)
    selection, writes = read_selection_revision(db), db.total_changes

    response = provider_configuration_endpoint(dto['source_ref'], ProviderConfigurationRequest(**payload))

    assert response.ok and response.data['binding'] == dto
    assert store.list_bindings(db) == before
    assert read_selection_revision(db) == selection and db.total_changes == writes
    assert events == clears == []


def test_full_configuration_policy_change_is_local_and_repeatable(db, monkeypatch):
    dto, events, clears = _saved_provider(db, monkeypatch)
    ref = dto['source_ref']
    before = store.get_binding(db, ref)
    selection, writes = read_selection_revision(db), db.total_changes
    request = ProviderConfigurationRequest(enabled=True, provider_id='example', resource_id=11,
        protocol='hysteria2', allow_automatic_member_switch=True, expected_revision=dto['binding_revision'])

    for payload in (request, request, ProviderConfigurationRequest(provider_id='example', resource_id=11)):
        response = provider_configuration_endpoint(ref, payload)
        assert response.ok and response.data['binding'] == {**dto, 'allow_automatic_member_switch': True}

    after = store.get_binding(db, ref)
    assert after == {**before, 'allow_automatic_member_switch': 1, 'updated_at': after['updated_at']}
    assert db.total_changes == writes + 1 and read_selection_revision(db) == selection
    assert clears == [] and len(events) == 1
    assert events[0]['event_code'] == 'subscription.provider_auto_switch_policy_changed'
    assert events[0]['previous_value'] == {'allow_automatic_member_switch': False}
    assert events[0]['new_value'] == {'allow_automatic_member_switch': True}


@pytest.mark.parametrize('payload,code', [
    ({'provider_id': 'example', 'resource_id': 11, 'expected_revision': 1}, 'PROVIDER_BINDING_REVISION_CONFLICT'),
    ({'resource_id': True}, 'PROVIDER_BINDING_REQUIRED'),
    ({'protocol': 'invalid'}, 'PROVIDER_PROTOCOL_UNSUPPORTED'),
    ({'provider_id': 'invalid'}, 'PROVIDER_NOT_CONFIGURED'),
])
def test_repeated_configuration_cannot_skip_validation(db, monkeypatch, payload, code):
    dto, events, clears = _saved_provider(db, monkeypatch)
    writes = db.total_changes
    response = provider_configuration_endpoint(dto['source_ref'], ProviderConfigurationRequest(**payload))
    assert not response.ok and response.error['code'] == code
    assert db.total_changes == writes and events == clears == []


@pytest.mark.parametrize('payload,current,selection_delta', [
    ({'resource_id': 22, 'allow_automatic_member_switch': True}, None, 1),
    ({'enabled': False}, '901', 1),
    ({'protocol': 'vless'}, '901', 1),
    ({'api_key': 'fixture-a', 'resource_id': 11}, None, 0),
])
def test_configuration_change_or_key_replacement(db, monkeypatch, payload, current, selection_delta):
    dto, events, clears = _saved_provider(db, monkeypatch)
    ref = dto['source_ref']
    other = store.get_binding(db, 'other')
    selection = read_selection_revision(db)
    updated = service.save_provider_configuration(ref, expected_revision=dto['binding_revision'], **payload)
    binding = store.get_binding(db, ref)
    assert updated['binding_revision'] == dto['binding_revision'] + 1
    assert binding['applied_revision'] == dto['binding_revision'] and binding['applied_member_id'] == '901'
    assert binding['current_member_id'] == current
    for field in ('enabled', 'resource_id', 'protocol', 'allow_automatic_member_switch'):
        assert updated[field] == payload.get(field, dto[field])
    assert read_selection_revision(db) == selection + selection_delta
    assert store.get_binding(db, 'other') == other
    assert clears == [True] and len(events) == 1
    assert events[0]['event_code'] == 'subscription.provider_configuration_changed'
    assert events[0]['details']['credential_replaced'] is ('api_key' in payload)
    assert 'fixture-' not in json.dumps([events, updated])


def test_automatic_member_switch_policy_is_local_persistent_and_revision_neutral(db, monkeypatch):
    dto = service.save_provider_configuration('a', enabled=True, api_key='key', resource_id=11)
    binding = store.get_binding(db, 'a')
    db.execute('UPDATE provider_bindings SET applied_member_id=?, applied_protocol=?, applied_at=1, applied_revision=? WHERE source_ref=?',
               ('1456', 'hysteria2', binding['binding_revision'], 'a'))
    revision = binding['binding_revision']
    monkeypatch.setattr(service, 'provider_adapter', lambda *_a, **_kw: pytest.fail('policy write must not call provider API'))
    monkeypatch.setattr('fwrouter_api.services.live_probe_cache.clear_live_probe_cache',
                        lambda: pytest.fail('policy write must not clear runtime probe state'))

    updated = service.save_provider_configuration(
        'a', allow_automatic_member_switch=True, expected_revision=revision,
    )

    persisted = store.get_binding(db, 'a')
    assert updated['allow_automatic_member_switch'] is True
    assert persisted['allow_automatic_member_switch'] == 1
    assert persisted['binding_revision'] == revision
    assert persisted['applied_revision'] == revision
    assert updated['resource_id'] == dto['resource_id']


def test_new_provider_binding_defaults_automatic_member_switch_to_disabled(db):
    dto = service.save_provider_configuration('a', enabled=True)
    assert dto['allow_automatic_member_switch'] is False
    assert store.get_binding(db, 'a')['allow_automatic_member_switch'] == 0


def test_current_provider_configuration_persists_without_schema_migration(db):
    from fwrouter_api.db.connection import initialize_database

    service.save_provider_configuration('source-a', enabled=True, api_key='fixture-secret', resource_id=11)
    before = store.get_binding(db, 'source-a')

    assert initialize_database()['ok'] is True

    after = store.get_binding(db, 'source-a')
    assert after['allow_automatic_member_switch'] == before['allow_automatic_member_switch']
    assert after['binding_revision'] == before['binding_revision']
    assert store.get_credential(db, 'source-a') == 'fixture-secret'


@pytest.mark.parametrize('key', [{'secret-value': 1}, 123, '', ['secret-value']])
def test_invalid_credential_is_not_reflected_in_response(db, key):
    ref='src:'+'a'*64
    response=provider_configuration_endpoint(ref,ProviderConfigurationRequest(enabled=True,api_key=key))
    assert not response.ok
    assert 'secret-value' not in response.model_dump_json()
    assert response.error['code']=='PROVIDER_CREDENTIAL_INVALID'


class Configs:
    def __init__(self, rows): self.rows=rows; self.calls=0
    def get_configs(self, **kwargs):
        self.calls+=1
        assert kwargs['budget'].max_requests==1
        return self.rows


@pytest.mark.parametrize('ids,selected', [([11],11), ([11,22],None), ([],None)])
def test_one_config_auto_select_and_multiple_configs_require_choice(db, ids, selected):
    service.save_provider_configuration('a',enabled=True,api_key='never-return-key')
    adapter=Configs([{'id':i,'name':f'Account config {i}','connection_url':'hysteria2://private-material'} for i in ids])
    result=service.discover_provider_configs('a',_adapter=adapter)
    assert result['selected_resource_id']==selected
    assert [row['resource_id'] for row in result['configs']]==ids
    assert 'private-material' not in json.dumps(result)
    assert adapter.calls==1
    if len(ids)>1:
        dto=service.save_provider_configuration('a',resource_id=22)
        assert dto['resource_id']==22


def _discovery_fixture(db, monkeypatch):
    dto, _, clears = _saved_provider(db, monkeypatch)
    ref, revision = dto['source_ref'], dto['binding_revision']
    for source in (ref, 'other'):
        store.record_discovery(db, source, store.get_binding(db, source)['binding_revision'], 6, 'hysteria2',
                               [{'server_id': 901, 'available_slots': 2}, {'server_id': 902, 'available_slots': 1}],
                               observed_at=100)
    store.update_member_preference(db, ref, 901, 6, 'hysteria2', auto_enabled=False, priority=3,
                                   expected_binding_revision=revision)
    local = {'member_id': service.provider_runtime_member_id(dto, 901, 'hysteria2'),
             'is_active': True, 'status': 'healthy', 'freshness': 'fresh', 'latency_ms': 17}
    monkeypatch.setattr(service, 'time', SimpleNamespace(time=lambda: 110))
    monkeypatch.setattr('fwrouter_api.services.subscription.get_subscription_state', lambda: {})
    monkeypatch.setattr('fwrouter_api.services.provider_recovery.emergency_override', lambda: None)
    def local_topologies(ids, *, _connection):
        binding = store.get_binding(_connection, ref)
        if binding['logical_server_id'] not in ids:
            return {}
        # The synthetic 17 ms result belonged to the original material only.
        member = local if binding['binding_revision'] == revision else {
            **local, 'status': 'unknown', 'freshness': 'unknown', 'latency_ms': None,
        }
        return {binding['logical_server_id']: {'members': [member]}}

    monkeypatch.setattr('fwrouter_api.services.logical_topology.get_logical_topologies', local_topologies)

    def project():
        return next(b for b in service.provider_projection()['bindings'] if b['source_ref'] == ref)

    return ref, revision, clears, local, project


@pytest.mark.parametrize('payload', [{}, {'enabled': True, 'resource_id': 11, 'protocol': 'hysteria2'}])
def test_switch_policy_refreshes_warm_settings_without_flushing_health(db, monkeypatch, payload):
    from fwrouter_api.services import live_probe_cache, ui_state_summary

    ref, revision, clears, _, project = _discovery_fixture(db, monkeypatch)
    selection = read_selection_revision(db)
    monkeypatch.setattr(live_probe_cache, 'monotonic', lambda: 100.0)
    monkeypatch.setattr(ui_state_summary, 'get_ui_display_snapshot', lambda: {'etag': 'same', 'display_settings': {}})
    monkeypatch.setattr(ui_state_summary, 'read_client_list_settings', lambda: {'etag': 'same'})
    monkeypatch.setattr(ui_state_summary, '_build_ui_settings_workspace', lambda *, display_settings: project())
    adapter = object()
    health = live_probe_cache.get_readonly_mihomo_health(adapter, loader=lambda: {'ok': True})
    workspace = ui_state_summary.get_ui_settings_workspace
    before = workspace()
    assert before['allow_automatic_member_switch'] is False and workspace() is before

    service.save_provider_configuration(ref, allow_automatic_member_switch=True, **payload)
    after = workspace()
    assert after['allow_automatic_member_switch'] is True
    assert after['binding_revision'] == after['applied_revision'] == revision
    assert read_selection_revision(db) == selection
    service.save_provider_configuration(ref, allow_automatic_member_switch=True, **payload)
    assert workspace() is after
    assert not clears and live_probe_cache.peek_readonly_mihomo_health(adapter) is health


@pytest.mark.parametrize("failure_on", [1, 2], ids=["before-verification", "after-verification"])
def test_optional_provider_capture_oserror_preserves_verdict(monkeypatch, failure_on):
    calls, verified = [], []
    verdict = {"ok": True, "error_code": None}

    def candidates(*_args):
        calls.append(True)
        if len(calls) == failure_on:
            raise OSError("synthetic lstat failure")
        return {"source-fixture": (1, "material-fixture")}

    def verify(_prepared):
        verified.append(True)
        sources = service._PROVIDER_VERIFIED_SOURCES.get()
        if sources is not None:
            sources.add("source-fixture")
        return verdict

    monkeypatch.setattr(service, "_provider_material_candidates", candidates)
    monkeypatch.setattr(service, "verify_provider_handoff", verify)
    with service.collect_provider_applied_receipts(SimpleNamespace(digest="a" * 64, revision=1)) as receipts:
        assert service.verify_provider_handoff_for_apply({}, operation_id="operation-fixture") is verdict
    assert verified == [True] and calls == [True] * failure_on and not receipts


@pytest.mark.parametrize(
    ("old_cache_flag", "old_measured"),
    [(True, False), (False, False), (None, False), (True, True), (None, True)],
    ids=["cached-or-joined", "passive-loader", "missing-cache-flag", "cached-with-unrelated-observation", "unflagged-measurement"],
)
def test_optional_provider_receipt_needs_its_own_uncached_member_measurement(monkeypatch, old_cache_flag, old_measured):
    from fwrouter_api.services import logical_topology, server_ping, subscription

    urls = [f"https://provider.example.invalid/{label}" for label in ("old", "new")]
    refs = [subscription._source_id(url) for url in urls]
    bindings = {
        ref: {"enabled": True, "source_ref": ref, "provider_id": "example",
              "binding_revision": 7, "logical_server_id": f"logical-{ordinal}",
              "current_member_id": "901", "current_location_id": "6", "observed_protocol": "hysteria2"}
        for ordinal, ref in enumerate(refs)
    }
    by_id = {binding["logical_server_id"]: binding for binding in bindings.values()}
    targets = {logical_id: f"Target {logical_id}" for logical_id in by_id}
    members = {logical_id: f"Member {logical_id}" for logical_id in by_id}
    state = {target: {"ok": True, "logical_runtime_target": target,
                      "effective_member_runtime_identity": members[logical_id]}
             for logical_id, target in targets.items()}
    runtime = SimpleNamespace(owner=("fixture", "fixture", "incarnation"), operations=SimpleNamespace(
        get_logical_group_state=state.__getitem__,
    ))
    fresh = True

    @contextmanager
    def session():
        def exact_member(_query, parameters):
            assert parameters[1] == service.provider_runtime_member_id(by_id[parameters[0]], "901", "hysteria2")
            return SimpleNamespace(fetchone=lambda: {"member_runtime_name": members[parameters[0]]})

        yield SimpleNamespace(execute=exact_member)

    def verify_probe(logical_id, **kwargs):
        assert kwargs["_runtime"] is runtime and kwargs["expected_selection_revision"] == 42
        ref = by_id[logical_id]["source_ref"]
        old = ref == refs[0]
        if (old and old_measured) or (not old and fresh):
            logical_topology._record_provider_verification_delay(logical_id, targets[logical_id], members[logical_id], 0)
        flag = old_cache_flag if old else not fresh
        return {"ok": True, "server_id": logical_id, "runtime_target": targets[logical_id],
                "runtime_adapter_id": "fixture",
                "active_member_id": service.provider_runtime_member_id(by_id[logical_id], "901", "hysteria2"),
                "active_member_runtime_name": members[logical_id], "latency_ms": 0,
                **({} if flag is None else {"probe_cache_reused": flag})}

    monkeypatch.setattr(service, "db_session", session)
    monkeypatch.setattr(service.store, "list_bindings", lambda _conn: list(bindings.values()))
    monkeypatch.setattr(service, "binding_for", bindings.get)
    monkeypatch.setattr(logical_topology, "get_logical_runtime_name", targets.__getitem__)
    monkeypatch.setattr(server_ping, "_ping_runtime", lambda _required: runtime)
    monkeypatch.setattr(server_ping, "_probe_revision", lambda **_kwargs: 42)
    monkeypatch.setattr(server_ping, "check_server_delay", verify_probe)
    monkeypatch.setattr(service, "_provider_material_candidates", lambda *_args: {ref: (7, f"same-{ref}") for ref in refs})
    prepared = {"refresh": {"batch": {"items": [{"ok": True, "url": url} for url in urls]}}}
    admission = SimpleNamespace(digest="a" * 64, revision=7)
    expected = {"ok": True, "skipped": False}

    assert service.verify_provider_handoff(prepared) == expected
    with service.collect_provider_applied_receipts(admission) as receipts:
        assert service.verify_provider_handoff_for_apply(prepared, operation_id="operation-one") == expected
        assert [(receipt.source_ref, receipt.binding_revision) for receipt in receipts] == [(refs[1], 7)]
        fresh = False
        assert service.verify_provider_handoff_for_apply(prepared, operation_id="operation-two") == expected
        assert not receipts
    assert logical_topology._PROVIDER_VERIFICATION_DELAYS.get() is None


@pytest.mark.parametrize("fixed", [False, True], ids=["ordinary", "fixed"])
def test_optional_provider_proof_oserror_preserves_real_pipeline_completion(monkeypatch, fixed):
    from fwrouter_api.services import subscription_pipeline as pipeline

    digest, revision = "a" * 64, 2
    promotion = {"ok": True, "digest": digest, "revision": revision}
    marker = {"status": "verified", "verified_digest": digest, "verified_revision": revision}
    readback = {"ok": True}
    admission = SimpleNamespace(
        digest=digest, revision=revision, refresh_refs={"source-fixture"},
        fixed=SimpleNamespace(observed={
            "selection": json.dumps(readback, sort_keys=True),
            "promotion": json.dumps(promotion, sort_keys=True),
            "marker": json.dumps(marker, sort_keys=True),
            "receipt": json.dumps({"ok": True}, sort_keys=True),
        }) if fixed else None,
    )
    writes, failures = [], []

    @contextmanager
    def unavailable_provider_session():
        failures.append(True)
        raise OSError("synthetic chmod failure storing optional receipt")
        yield

    @contextmanager
    def readback_session():
        yield object()

    def completed(prepared, *, inventory_admission):
        assert inventory_admission is admission
        assert service.verify_provider_handoff_for_apply(prepared, operation_id="hidden-proof-id") == readback
        if not fixed:
            service.record_provider_applied(prepared)  # Existing ordinary applied write is pre-promotion.
        return {
            "ok": True, "runtime_verified": True, "outcome": "no_op", "stage": "already_current",
            "xray_vpn_auto_reconcile": {"status": "success"},
            "xray_profile_reconcile": {"ok": True, "inventory_generation_promotion": promotion,
                                       "pre_publication_verification": readback},
        }

    monkeypatch.setattr("fwrouter_api.adapters.xray_common.xray_writer_guard", lambda **_kw: nullcontext())
    monkeypatch.setattr("fwrouter_api.adapters.xray_common.xray_writer_guard_is_held", lambda: True)
    monkeypatch.setattr("fwrouter_api.services.xray_vpn_auto_pending.get_xray_vpn_auto_pending_state", lambda: {"pending": False})
    monkeypatch.setattr("fwrouter_api.services.bootstrap._has_completed_staged_xray_publication", lambda _profile: True)
    monkeypatch.setattr("fwrouter_api.db.connection.db_session", readback_session)
    monkeypatch.setattr(pipeline, "_claim_subscription_inventory_admission", lambda **_kw: admission)
    monkeypatch.setattr(pipeline, "_bind_refresh_owner", lambda ad, _prepared: ad)
    monkeypatch.setattr(pipeline, "_apply_prepared_subscription_refresh_under_xray_guard", completed)
    monkeypatch.setattr(pipeline, "_promote_subscription_inventory_generation", lambda _ad: promotion)
    monkeypatch.setattr(pipeline, "_subscription_inventory_checkpoint_write_gate", lambda: {"ok": True, "status": "clear"})
    monkeypatch.setattr(pipeline, "_refresh_refs", lambda _prepared: admission.refresh_refs)
    monkeypatch.setattr(pipeline, "_refresh_owner_matches", lambda _conn, ad: ad is admission)
    monkeypatch.setattr(pipeline, "_fixed_receipt", lambda _fixed: {"ok": True})
    monkeypatch.setattr(pipeline, "_read_subscription_native_generation", lambda _conn: marker)
    monkeypatch.setattr(pipeline, "_write_applied_refresh_event", lambda _result: None)
    def verify(_prepared):
        service._PROVIDER_VERIFIED_SOURCES.get().add("source-fixture")
        return readback

    monkeypatch.setattr(service, "_provider_material_candidates", lambda *_args: {"source-fixture": (1, "material-fixture")})
    monkeypatch.setattr(service, "verify_provider_handoff", verify)
    monkeypatch.setattr(service, "record_provider_applied", lambda _prepared: writes.append(True))
    monkeypatch.setattr(service, "db_session", unavailable_provider_session)

    result = pipeline.apply_prepared_subscription_refresh({})
    assert writes == failures == [True]
    assert (result["ok"], result["runtime_verified"], result["outcome"], result["stage"]) == (True, True, "no_op", "already_current")
    assert result["inventory_generation_promotion"] == promotion
    assert "hidden-proof-id" not in json.dumps(result) and "material-fixture" not in json.dumps(result)


def test_same_resource_discovery_preserves_applied_health(db, monkeypatch):
    ref, _, clears, _, project = _discovery_fixture(db, monkeypatch)
    before, selection = store.get_binding(db, ref), read_selection_revision(db)
    for ids in ([11], [11, 22], [11]):
        adapter = Configs([{'id': i, 'name': 'Public label'} for i in ids])
        result = service.discover_provider_configs(ref, _adapter=adapter)
        assert result['selected_resource_id'] == 11
        assert store.get_binding(db, ref) == {**before, 'available_configs_json': json.dumps(result['configs'])}
        writes = db.total_changes
        assert service.discover_provider_configs(ref, _adapter=adapter) == result
        assert db.total_changes == writes and adapter.calls == 2
        current = next(m for m in project()['members'] if m['current'])
        assert current['local_health'] == 'healthy' and current['latency_ms'] == 17
    assert read_selection_revision(db) == selection and not clears


@pytest.mark.parametrize('ids,selected', [([22], 22), ([], None), ([22, 33], None)])
def test_discovery_retires_only_replaced_resource(db, monkeypatch, ids, selected):
    ref, revision, clears, local, project = _discovery_fixture(db, monkeypatch)
    before, members = store.get_binding(db, ref), store.list_members(db, ref)
    other = store.get_binding(db, 'other'), store.list_members(db, 'other')
    selection = read_selection_revision(db)
    result = service.discover_provider_configs(ref, _adapter=Configs([{'id': i} for i in ids]))
    assert result['selected_resource_id'] == selected
    after = store.get_binding(db, ref)
    assert after['resource_id'] == str(selected or '') and after['binding_revision'] == revision + 1
    assert all(after[k] is None for k in ('current_member_id', 'current_location_id', 'observed_protocol', 'observed_at'))
    assert all(after[k] == before[k] for k in ('applied_member_id', 'applied_protocol', 'applied_revision', 'applied_at'))
    assert store.list_members(db, ref) == [dict(m, advertised=0) for m in members]
    assert (store.get_binding(db, 'other'), store.list_members(db, 'other')) == other
    assert read_selection_revision(db) == selection + 1 and clears == [True]
    assert not any(m['current'] or m['fresh'] or m['switch_eligible'] for m in project()['members'])
    if selected:
        store.record_config(db, ref, revision + 1, {'server_id': 901, 'location_id': 6, 'protocol': 'hysteria2'}, observed_at=105)
        store.record_discovery(db, ref, revision + 1, 6, 'hysteria2', [{'server_id': 901}], observed_at=106)
        current = next(m for m in project()['members'] if m['current'])
        assert current['fresh'] and current['local_health'] == 'unknown' and current['latency_ms'] is None
        local['is_active'] = False
        store.record_applied(db, ref, revision=revision + 1, member_id=901, protocol='hysteria2', applied_at=107)
        assert project()['members'][0]['local_health'] == 'unknown'
        local['is_active'] = True
        current = next(m for m in project()['members'] if m['current'])
        assert current['fresh'] and current['local_health'] == 'unknown' and current['latency_ms'] is None


def test_discovery_late_selection_conflict_rolls_back(db, monkeypatch):
    ref, _, clears, _, _ = _discovery_fixture(db, monkeypatch)
    db.commit()

    @contextmanager
    def transaction():
        with db:
            yield db

    def snapshot():
        return store.list_bindings(db), store.list_members(db, ref), store.list_members(db, 'other'), read_selection_revision(db)

    def conflict(conn, *, expected_revision):
        assert expected_revision == read_selection_revision(conn)
        assert store.get_binding(conn, ref)['resource_id'] == '22'
        assert not any(m['advertised'] for m in store.list_members(conn, ref))
        return None

    before = snapshot()
    monkeypatch.setattr(service, 'db_session', transaction)
    monkeypatch.setattr('fwrouter_api.services.vpn_auto_selection_state.advance_selection_revision', conflict)
    with pytest.raises(service.ProviderError, match='VPN_AUTO_SELECTION_STALE_STATE'):
        service.discover_provider_configs(ref, _adapter=Configs([{'id': 22}]))
    assert snapshot() == before and not clears


@pytest.mark.parametrize('age,expected', [(0, True), (10, True), (-1, False), (11, False)])
def test_discovery_scope_and_age_gate_switch_only(db, monkeypatch, age, expected):
    ref, revision, _, _, project = _discovery_fixture(db, monkeypatch)
    for location, protocol in [(7, 'hysteria2'), (6, 'vless')]:
        store.record_discovery(db, ref, revision, location, protocol, [{'server_id': 901}], observed_at=110)
    store.record_discovery(db, ref, revision, 6, 'hysteria2', [{'server_id': 902, 'available_slots': 1}], observed_at=110 - age)
    members = project()['members']
    current, = [m for m in members if m['current']]
    assert (current['location_id'], current['protocol'], current['local_health']) == ('6', 'hysteria2', 'healthy')
    candidate = next(m for m in members if m['member_id'] == '902')
    assert candidate['fresh'] is expected and candidate['switch_eligible'] is expected
    assert candidate['available_slots'] == (1 if expected else None)
    candidates = service.provider_candidates(ref, automatic=False)
    assert [row['member_id'] for row in candidates] == (['902'] if expected else [])


@pytest.mark.parametrize('change,expected', [
    ({}, 'up'), ({'age': 15, 'status': 'down'}, 'down'), ({'status': 'unavailable'}, 'unavailable'),
    ({'age': -1}, 'unknown'), ({'age': 16}, 'unknown'), ({'member_id': '902'}, 'unknown'),
    ({'protocol': 'vless'}, 'unknown'), ({'scope': '902:hysteria2'}, 'unknown'), ({'other': True}, 'unknown'),
    ({'old': True}, 'unknown'), ({'outcome': 'failed'}, 'unknown'), ({'status': 'unknown'}, 'unknown'),
    ({'status': None}, 'unknown'), ({'enabled': False}, 'unknown'), ({'selected': 'vless'}, 'unknown'),
])
def test_provider_status_requires_matching_fresh_evidence(db, monkeypatch, change, expected):
    ref, revision, _, _, project = _discovery_fixture(db, monkeypatch)
    db.execute('UPDATE provider_bindings SET enabled=?, protocol=? WHERE source_ref=?',
               (change.get('enabled', True), change.get('selected', 'hysteria2'), ref))
    data = {'member_id': change.get('member_id', '901'), 'protocol': change.get('protocol', 'hysteria2')}
    if change.get('status', 'up') is not None:
        data['status'] = change.get('status', 'up')
    store.update_observation(db, 'other' if change.get('other') else ref, kind='recovery_status',
                             safe_data=data, scope_key=change.get('scope', '901:hysteria2'),
                             observed_at=110 - change.get('age', 0), outcome=change.get('outcome', 'success'),
                             revision=revision - 1 if change.get('old') else revision)
    evidence = project()['provider_evidence']
    assert evidence['status'] == expected and evidence['fresh'] is (expected != 'unknown')


def test_warm_workspace_expires_typed_provider_evidence_without_flushing_health(db, monkeypatch):
    from fwrouter_api.services import live_probe_cache, ui_state_summary

    ref, revision, clears, _, _ = _discovery_fixture(db, monkeypatch)
    store.update_observation(db, ref, kind='recovery_status', scope_key='901:hysteria2',
                             safe_data={'member_id': '901', 'protocol': 'hysteria2', 'status': 'up'},
                             observed_at=96, outcome='success', revision=revision)
    provider = service.provider_projection()
    binding = next(item for item in provider['bindings'] if item['source_ref'] == ref)
    original = binding['provider_evidence']
    # Untrusted/missing timing in an otherwise typed workspace must never become availability.
    for extra in ({}, {'observed_at': '96'}, {'observed_at': 96, 'fresh': False},
                  {'observed_at': 96, 'status': 'unknown'}, {'observed_at': 0}):
        provider['bindings'].append({'provider_evidence': {'status': 'up', 'fresh': True, **extra}})
    retained = {'subscription': {'provider_managed': provider}}
    loads = []

    def build(*, display_settings):
        loads.append(display_settings)
        return retained

    now = [110]
    monkeypatch.setattr(ui_state_summary, 'time', lambda: now[0])
    monkeypatch.setattr(live_probe_cache, 'monotonic', lambda: 100.0)
    monkeypatch.setattr(ui_state_summary, 'get_ui_display_snapshot', lambda: {'etag': 'provider-evidence-expiry', 'display_settings': {}})
    monkeypatch.setattr(ui_state_summary, 'read_client_list_settings', lambda: {'etag': 'provider-evidence-expiry'})
    monkeypatch.setattr(ui_state_summary, '_build_ui_settings_workspace', build)
    adapter = object()
    health = live_probe_cache.get_readonly_mihomo_health(adapter, loader=lambda: {'ok': True})

    def read_bindings():
        return ui_state_summary.get_ui_settings_workspace()['subscription']['provider_managed']['bindings']

    warm = read_bindings()
    measured = next(item for item in warm if item.get('source_ref') == ref)
    assert measured['provider_evidence'] == {'status': 'up', 'fresh': True, 'observed_at': 96, 'valid_for_ms': 1000}
    assert measured['members'] is binding['members']
    assert all(row['provider_evidence']['status'] == 'unknown'
               and row['provider_evidence']['fresh'] is False
               and 'valid_for_ms' not in row['provider_evidence'] for row in warm[-5:])
    for cutoff in (111, 112):
        now[0] = cutoff
        expired = next(item for item in read_bindings() if item.get('source_ref') == ref)
        assert expired['provider_evidence'] == {'status': 'unknown', 'fresh': False, 'observed_at': 96}
        assert expired['members'] is binding['members']

    now[0] = 14
    assert read_bindings()[-1]['provider_evidence'] == {
        'status': 'up', 'fresh': True, 'observed_at': 0, 'valid_for_ms': 1000,
    }
    assert loads == [{}] and not clears
    assert binding['provider_evidence'] is original and original == {'status': 'up', 'fresh': True, 'observed_at': 96}
    assert live_probe_cache.peek_readonly_mihomo_health(adapter) is health


def test_disabled_discovery_never_calls_provider(db):
    service.save_provider_configuration('a',enabled=False,api_key='test')
    adapter=Configs([])
    with pytest.raises(service.ProviderError,match='PROVIDER_DISABLED'):
        service.discover_provider_configs('a',_adapter=adapter)
    assert adapter.calls==0


def test_unknown_source_discovery_returns_not_found_without_provider_io(db, monkeypatch):
    monkeypatch.setattr('fwrouter_api.services.subscription._subscription_url_for_source_ref', lambda _ref: None)
    monkeypatch.setattr(service, 'binding_for', lambda _ref: pytest.fail('unknown source must be rejected before binding lookup'))
    adapter=Configs([])
    with pytest.raises(service.ProviderError,match='SUBSCRIPTION_SOURCE_NOT_FOUND'):
        service.discover_provider_configs('src:'+'0'*64,_adapter=adapter)
    assert adapter.calls==0


def test_member_runtime_identity_is_account_and_source_scoped(db):
    a=service.save_provider_configuration('a',enabled=True,api_key='key-a',resource_id=11)
    b=service.save_provider_configuration('b',enabled=True,api_key='key-b',resource_id=22)
    assert service.provider_runtime_member_id(a,1456,'hysteria2') != service.provider_runtime_member_id(b,1456,'hysteria2')


@pytest.mark.parametrize('verified',[True,False])
def test_enable_selects_scoped_candidate_and_always_requests_effective_apply(db, monkeypatch, verified):
    from test_provider_managed_integration import FakeAdapter
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision, selection_pool_signature

    service.save_provider_configuration('a',enabled=True,api_key='key-a',resource_id=1234)
    service.save_provider_configuration('b',enabled=True,api_key='key-b',resource_id=1234)
    with db as connection:
        expected_selection_revision = read_selection_revision(connection)
        expected_pool_signature = selection_pool_signature(connection)
    adapter=FakeAdapter()
    calls=[]
    def refresh(binding, config, **kwargs):
        calls.append((binding['source_ref'],config['server_id'],kwargs))
        return {'ok':verified,'runtime_verified':verified,'last_good_retained':not verified}
    monkeypatch.setattr(service,'_refresh_with_material',refresh)
    result=service.execute_provider_operation(
        'a', 'enable', _adapter=adapter,
        expected_selection_revision=expected_selection_revision,
        expected_selection_pool_signature=expected_pool_signature,
    )
    assert len(calls) == 1
    source_ref, server_id, handoff = calls[0]
    assert (source_ref, server_id) == ('a', 901)
    assert handoff['select_logical'] is True
    assert handoff['selection_revision'] == read_selection_revision(db)
    assert isinstance(handoff['operation_id'], str) and handoff['operation_id']
    assert 'runtime_incarnation' in handoff
    assert result['ok'] is verified
    assert result['runtime_verified'] is verified
    assert store.get_binding(db,'a')['enabled']==1
    assert store.get_binding(db,'b')['current_member_id'] is None
    if not verified:
        assert result['outcome']=='failed' and result['last_good_retained']


def test_enable_omitted_current_with_negative_preference_retains_last_good(db,monkeypatch):
    from test_provider_managed_integration import FakeAdapter
    service.save_provider_configuration('a',enabled=True,api_key='test',resource_id=1234)
    binding=store.get_binding(db,'a')
    store.record_config(db,'a',binding['binding_revision'],{'server_id':901,'location_id':6,'protocol':'hysteria2'})
    store.update_member_preference(db,'a',901,6,'hysteria2',auto_enabled=False,expected_binding_revision=binding['binding_revision'])
    adapter=FakeAdapter()
    adapter.discover=lambda *args, **kwargs: []
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:pytest.fail('No candidate must not apply'))
    result=service.execute_provider_operation('a','enable',_adapter=adapter)
    assert not result['ok'] and result['last_good_retained']
    assert result['error_code']=='PROVIDER_CANDIDATE_UNAVAILABLE'
    assert store.get_binding(db,'a')['enabled']==1


def test_configuration_audit_contains_only_safe_configuration(db,monkeypatch):
    events=[]
    monkeypatch.setattr('fwrouter_api.services.events.write_audit_event',lambda **kw:events.append({k:v for k,v in kw.items() if k!='connection'}))
    service.save_provider_configuration('a',enabled=True,api_key='never-audit-me',resource_id=1234)
    assert len(events)==1
    assert 'never-audit-me' not in json.dumps(events)
    assert events[0]['new_value']['configured'] is True


def test_key_replacement_invalidates_observation_but_preserves_last_good_application(db):
    dto=service.save_provider_configuration('a',enabled=True,api_key='old',resource_id=1234)
    store.record_config(db,'a',dto['binding_revision'],{'server_id':901,'location_id':6,'protocol':'hysteria2'})
    store.record_applied(db,'a',revision=dto['binding_revision'],member_id=901,protocol='hysteria2',applied_at=100)
    service.save_provider_configuration('a',api_key='new')
    binding=store.get_binding(db,'a')
    assert binding['current_member_id'] is None
    assert binding['applied_member_id']=='901' and binding['applied_at']==100
    assert binding['applied_revision']!=binding['binding_revision']


@pytest.mark.parametrize('verified',[True,False])
def test_enable_imports_current_without_implicit_switch_and_retains_partial_apply(db,monkeypatch,verified):
    from test_provider_managed_integration import FakeAdapter
    dto=service.save_provider_configuration('a',enabled=True,api_key='key',resource_id=1234)
    store.record_discovery(db,'a',dto['binding_revision'],6,'hysteria2',[{'server_id':901,'available_slots':2},{'server_id':902,'available_slots':2}])
    store.update_member_preference(db,'a',902,6,'hysteria2',priority=5,expected_binding_revision=dto['binding_revision'])
    store.record_applied(db,'a',revision=dto['binding_revision'],member_id=900,protocol='hysteria2',applied_at=100)
    adapter=FakeAdapter()
    adapter.discover=lambda *args,**kw:[{'server_id':901,'available_slots':2},{'server_id':902,'available_slots':2}]
    switches=[]
    def switch(config, location, member, protocol, **kw):
        switches.append((config,location,member,protocol))
        return dict(adapter.mutation_result,server_id=member)
    adapter.switch_member=switch
    monkeypatch.setattr(service,'_refresh_with_material',lambda *args,**kw:{'ok':verified,'runtime_verified':verified,'last_good_retained':not verified,'outcome':'success' if verified else 'partial'})
    result=service.execute_provider_operation('a','enable',_adapter=adapter)
    assert switches==[]
    assert result['actual_member_id']=='901' and result['requested_member_id']=='901'
    assert result['ok'] is verified
    if not verified:
        assert result['outcome']=='partial' and result['last_good_retained']
        assert store.get_binding(db,'a')['applied_member_id']=='900'


def test_enable_exact_effective_readback_cannot_accept_old_active_server(db,monkeypatch):
    from test_provider_managed_integration import _install_provider_readback_runtime

    dto=service.save_provider_configuration('a',enabled=True,api_key='test',resource_id=1234)
    store.record_config(
        db, 'a', dto['binding_revision'],
        {'server_id':901,'location_id':6,'protocol':'hysteria2'},
    )
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision

    binding=store.get_binding(db,'a')
    selection_revision=read_selection_revision(db)
    runtime = SimpleNamespace(
        get_logical_group_state=lambda _: {"effective_member_runtime_identity": "new-member"},
        get_active_server_id=lambda: "old-runtime-server",
    )
    _install_provider_readback_runtime(monkeypatch, db, binding["logical_server_id"], runtime)
    with service.material_handoff(
        binding,
        {'server_id':901,'location_id':6,'protocol':'hysteria2'},
        select_logical=True,
        selection_revision=selection_revision,
        operation_id='provider-readback-fixture',
    ):
        result=service.verify_provider_handoff()
    assert not result['ok'] and result['error_code']=='PROVIDER_EFFECTIVE_TARGET_UNCONFIRMED'


def test_api_configuration_and_projection_never_return_key_or_create_secret_jobs(monkeypatch,tmp_path):
    from fastapi.testclient import TestClient
    from fwrouter_api.core.config import get_settings
    from fwrouter_api.db.connection import db_session,initialize_database
    from fwrouter_api.main import create_app
    from fwrouter_api.services.subscription import _source_id
    monkeypatch.setenv('FWROUTER_STATE_DIR',str(tmp_path/'state'))
    get_settings.cache_clear();initialize_database()
    url='https://ordinary.example.test/subscription'
    ref=_source_id(url)
    with db_session() as connection:
        connection.execute("INSERT INTO subscription_state(id,url,status,metadata_json) VALUES(1,?,'success',?)",(url,json.dumps({'subscriptions':{'items':[{'url':url,'enabled':True}]}})))
    client=TestClient(create_app(enable_startup_tasks=False))
    response=client.post(f'/api/v2/subscription/sources/{ref}/provider/configuration',json={'enabled':True,'api_key':'fixture-private-key','resource_id':11})
    assert response.status_code==200 and response.json()['ok']
    assert response.json()['data']['binding']['configured'] is True
    projection=client.get('/api/v2/subscription')
    assert 'fixture-private-key' not in response.text+projection.text
    assert 'api_key' not in response.text+projection.text
    with db_session() as connection:
        events=[row[0] for row in connection.execute('SELECT details_json FROM operational_logs')]
        assert 'fixture-private-key' not in repr(events)
        assert connection.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]==0
        assert store.get_credential(connection,ref)=='fixture-private-key'


def test_environment_credentials_do_not_replace_explicit_provider_secret(db,monkeypatch):
    from pydantic import SecretStr
    from fwrouter_api.db.connection import initialize_database

    store.save_binding(db,'a','example',11,'logical-a','hysteria2',True)
    store.set_credential(db,'a','user-replacement')
    monkeypatch.setattr('fwrouter_api.core.config.get_settings',lambda:SimpleNamespace(example_api_key=SecretStr('bootstrap-fixture-key'),example_config_id=11))

    assert initialize_database()['ok'] is True

    assert store.get_credential(db,'a')=='user-replacement'


def test_settings_projection_and_locale_reads_do_not_call_provider(db,monkeypatch):
    monkeypatch.setattr(service,'provider_adapter',lambda *a,**kw:pytest.fail('Projection must be local'))
    monkeypatch.setattr('fwrouter_api.services.subscription.get_subscription_state',lambda:{'metadata':{'subscriptions':{'items':[{'url':'https://ordinary.example.test/one'},{'url':'https://other.example.test/two'}]}}})
    monkeypatch.setattr('fwrouter_api.services.provider_recovery.emergency_override',lambda:None)
    service.save_provider_configuration('a',enabled=True,api_key='fixture-only',resource_id=1)
    service.save_provider_configuration('b',enabled=True,api_key='fixture-other',resource_id=2)
    for _ in range(3):
        projection=service.provider_projection()
        assert len(projection['bindings'])==4
        assert 'fixture-only' not in json.dumps(projection)


def test_enable_current_omitted_from_discovery_still_requires_verified_local_apply(db,monkeypatch):
    from test_provider_managed_integration import FakeAdapter
    from fwrouter_api.services.vpn_auto_selection_state import read_selection_revision, selection_pool_signature

    service.save_provider_configuration('a',enabled=True,api_key='key',resource_id=1234)
    with db as connection:
        expected_selection_revision = read_selection_revision(connection)
        expected_pool_signature = selection_pool_signature(connection)
    adapter=FakeAdapter()
    adapter.discover=lambda *args,**kw:[{'server_id':902,'available_slots':2}]
    calls=[]
    monkeypatch.setattr(service,'_refresh_with_material',lambda binding,config,**kw:calls.append((config['server_id'],kw)) or {'ok':True,'runtime_verified':True})
    result=service.execute_provider_operation(
        'a', 'enable', _adapter=adapter,
        expected_selection_revision=expected_selection_revision,
        expected_selection_pool_signature=expected_pool_signature,
    )
    assert result['ok'] and len(calls) == 1
    server_id, handoff = calls[0]
    assert server_id == 901
    assert handoff['select_logical'] is True
    assert handoff['selection_revision'] == read_selection_revision(db)
    assert isinstance(handoff['operation_id'], str) and handoff['operation_id']
    assert 'runtime_incarnation' in handoff
    assert not any(call[0]=='switch' for call in adapter.calls)


def test_enable_current_material_does_not_require_old_discovery_revision(db,monkeypatch):
    from test_provider_managed_integration import FakeAdapter
    dto=service.save_provider_configuration('a',enabled=True,api_key='old',resource_id=1234)
    store.record_config(db,'a',dto['binding_revision'],{'server_id':901,'location_id':6,'protocol':'hysteria2'})
    service.save_provider_configuration('a',api_key='replacement',resource_id=1234)
    adapter=FakeAdapter();adapter.discover=lambda *a,**kw:[]
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:{'ok':True,'runtime_verified':True})
    result=service.execute_provider_operation('a','enable',_adapter=adapter)
    assert result['ok'] and result['actual_member_id']=='901'


def test_config_discovery_cannot_echo_write_only_key_in_label(db):
    service.save_provider_configuration('a',enabled=True,api_key='private-test-key')
    result=service.discover_provider_configs('a',_adapter=Configs([{'id':11,'name':'prefix private-test-key suffix'}]))
    assert 'private-test-key' not in json.dumps(result)
    assert result['configs'][0]['label']=='11'


@pytest.mark.parametrize("version", [True, 1.0, "1", 0, 2])
def test_provider_version_is_checked_before_credential_lookup(version):
    with pytest.raises(LookupError):
        provider_adapter("example", contract_version=version,
                         settings_getter=lambda: pytest.fail("unexpected credential lookup"))


@pytest.mark.parametrize("change", ["disabled", "foreign"])
def test_provider_factory_cannot_receive_another_bindings_key(db, change):
    from fwrouter_api.adapters.provider_base import ProviderError
    service.save_provider_configuration("a", enabled=True, api_key="fixture-value", resource_id=11)
    if change == "disabled":
        db.execute("UPDATE provider_bindings SET enabled=0 WHERE source_ref='a'")
    else:
        db.execute("UPDATE provider_bindings SET provider_id='other' WHERE source_ref='a'")
    with pytest.raises(ProviderError, match="PROVIDER_NOT_CONFIGURED"):
        provider_adapter("example", source_ref="a",
                         client_factory=lambda *a, **k: pytest.fail("unexpected client creation"))


def test_provider_factory_rejects_stale_binding_before_creation(db):
    from fwrouter_api.adapters.provider_base import ProviderError

    ref = "source:one"
    service.save_provider_configuration(ref, enabled=True, api_key="fixture-value", resource_id=11)
    revision = store.get_binding(db, ref)["binding_revision"]
    service.save_provider_configuration(ref, api_key="fixture-replacement")
    with pytest.raises(ProviderError, match="PROVIDER_BINDING_REVISION_CONFLICT"):
        provider_adapter("example", f"{ref}:{revision}", source_ref=ref,
                         client_factory=lambda *a, **k: pytest.fail("unexpected client creation"))
    calls = []
    provider_adapter("example", source_ref=ref, client_factory=lambda *a, **k: calls.append(k))
    assert calls == [{"binding_revision": f"{ref}:{store.get_binding(db, ref)['binding_revision']}"}]


def test_provider_instance_is_scoped_to_offered_operations_and_version():
    from fwrouter_api.services.provider_adapters import ProviderRegistry
    from fwrouter_api.adapters.registry import AdapterContractError

    registry = ProviderRegistry()
    reader = SimpleNamespace(provider_id="sample", get_configs=lambda: [])
    registry.register(reader)
    assert registry.get("sample", requires=("get_configs",)) is reader
    for options in ({"version": 1.0}, {"requires": ("switch_member",)}):
        with pytest.raises(LookupError):
            registry.get("sample", **options)
    with pytest.raises(AdapterContractError):
        registry.register(SimpleNamespace(provider_id="sample", contract_version=2))
    with pytest.raises(AdapterContractError):
        registry.register(SimpleNamespace(provider_id="SAMPLE"))
    assert registry.ids() == ("sample",)
    reader.get_configs = None
    with pytest.raises(LookupError):
        registry.get("sample", requires=("get_configs",))
