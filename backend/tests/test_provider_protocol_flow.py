from __future__ import annotations

import json
import pytest
from fwrouter_api.adapters.provider_base import ProviderError, RequestBudget
from fwrouter_api.adapters import stealthsurf_protocols as profiles
from fwrouter_api.services import provider_managed as service
from fwrouter_api.db import provider_managed as store
from test_provider_managed_integration import _operation_setup, CONNECTION_URL

TROJAN = "trojan://fixture-password@vpn.example.test:443?security=tls&sni=example.test#fixture"


def setup(monkeypatch):
    conn, binding, fake = _operation_setup(monkeypatch)
    fake.supported_protocols = tuple(p.key for p in profiles.PROFILES)
    store.record_config(conn, 'source-a', binding['binding_revision'], {
        'server_id': 900, 'location_id': 6, 'protocol': 'hysteria2'})
    store.record_applied(conn, 'source-a', revision=binding['binding_revision'], member_id=900,
                         protocol='hysteria2', applied_at=100)
    monkeypatch.setattr('fwrouter_api.services.events.write_audit_event', lambda **kw: None)
    fake.mutation_result = {'id':1234,'server_id':900,'location_id':6,'protocol':'hysteria2','connection_url':CONNECTION_URL}
    target = {'id':1234,'server_id':901,'location_id':6,'protocol':'trojan','connection_url':TROJAN}
    def change(*args, **kwargs):
        fake.calls.append(('change_protocol',*args))
        fake.mutation_result = target
        return target
    fake.change_protocol = change
    return conn,binding,fake,target


def test_wire_mapping_is_at_adapter_boundary():
    for p in profiles.PROFILES:
        assert profiles.wire_protocol(p.key) == p.wire_id
        assert profiles.normalize_config({'protocol':p.wire_id,'connection_url':'private'}) == {
            'protocol':p.key,'connection_url':'private'}
    assert profiles.wire_protocol('wireguard') == 'wg'
    assert profiles.wire_protocol('amneziawg2') == 'amnezia-wg-2'
    with pytest.raises(ProviderError): profiles.wire_protocol('wg')
    with pytest.raises(ProviderError): profiles.normalize_config({'protocol':'unknown'})


def test_protocol_change_persists_intent_and_uses_common_pipeline(monkeypatch):
    conn,binding,fake,target=setup(monkeypatch)
    calls=[]
    def refresh(bound, config, **kwargs):
        calls.append((bound,config,kwargs))
        assert bound['protocol']=='trojan'
        assert service._normalized_refresh(bound, config).servers[0].raw['type']=='trojan'
        store.record_applied(conn,'source-a',revision=bound['binding_revision'],member_id=901,protocol='trojan')
        return {'ok':True,'runtime_verified':True,'last_good_retained':False}
    monkeypatch.setattr(service,'_refresh_with_material',refresh)
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',expected_revision=binding['binding_revision'],_adapter=fake)
    assert result['ok'] and result['runtime_verified'] and result['outcome']=='verified'
    assert [x[0] for x in fake.calls]==['get_configs','change_protocol']
    current=store.get_binding(conn,'source-a')
    assert current['protocol']==current['observed_protocol']==current['applied_protocol']=='trojan'
    assert current['applied_revision']==current['binding_revision']==binding['binding_revision']+1
    assert len(calls)==1 and calls[0][1] is target
    assert 'fixture-password' not in json.dumps(result)
    assert 'fixture-password' not in conn.execute('select safe_json from provider_evidence order by observed_at desc').fetchone()[0]


@pytest.mark.parametrize('outcome',['partial','failed','unconfirmed'])
def test_protocol_apply_failure_preserves_last_good(monkeypatch,outcome):
    conn,binding,fake,_=setup(monkeypatch)
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:{'ok':False,'runtime_verified':False,'outcome':outcome,'last_good_retained':True})
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert not result['ok'] and result['outcome']==outcome and result['last_good_retained']
    current=store.get_binding(conn,'source-a')
    assert current['protocol']==current['observed_protocol']=='trojan'
    assert current['applied_member_id']=='900' and current['applied_protocol']=='hysteria2'
    assert current['applied_revision']==binding['binding_revision']


def test_protocol_timeout_is_not_replayed_and_retains_old_observation(monkeypatch):
    conn,binding,fake,_=setup(monkeypatch)
    def timeout(*a,**kw):
        fake.calls.append(('change_protocol',))
        raise ProviderError('TIMEOUT',retryable=True)
    fake.change_protocol=timeout
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['outcome']=='unconfirmed' and result['last_good_retained']
    assert [x[0] for x in fake.calls]==['get_configs','change_protocol']
    current=store.get_binding(conn,'source-a')
    assert current['protocol']=='trojan' and current['observed_protocol']=='hysteria2'
    assert current['applied_protocol']=='hysteria2' and current['applied_revision']==binding['binding_revision']


def test_documented_incomplete_mutation_requires_one_authoritative_get(monkeypatch):
    _,_,fake,target=setup(monkeypatch)
    original=fake.change_protocol
    def change(*a,**kw):
        original(*a,**kw)
        return {'server_id':901,'connection_url':TROJAN}
    fake.change_protocol=change
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:{'ok':True,'runtime_verified':True})
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['ok']
    assert [x[0] for x in fake.calls]==['get_configs','change_protocol','get_configs']


def test_stale_post_mutation_config_is_unconfirmed(monkeypatch):
    conn,_,fake,_=setup(monkeypatch)
    def change(*a,**kw):
        fake.calls.append(('change_protocol',))
        return {'server_id':901,'connection_url':TROJAN}
    fake.change_protocol=change
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:pytest.fail('Must not apply stale material'))
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['outcome']=='unconfirmed' and result['error_code']=='PROVIDER_PROTOCOL_MISMATCH'
    current=store.get_binding(conn,'source-a');assert current['protocol']=='trojan' and current['applied_protocol']=='hysteria2'


def test_unsupported_protocol_rejected_before_http_or_intent(monkeypatch):
    conn,binding,fake,_=setup(monkeypatch)
    result=service.execute_provider_operation('source-a','protocol',protocol='tuic',_adapter=fake)
    assert result['error_code']=='PROVIDER_PROTOCOL_UNSUPPORTED' and fake.calls==[]
    assert store.get_binding(conn,'source-a')['binding_revision']==binding['binding_revision']


def test_extended_protocol_settings_reject_before_mutation(monkeypatch):
    conn,binding,fake,_=setup(monkeypatch)
    fake.mutation_result['is_extended_settings_enabled']=True
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['error_code']=='PROVIDER_PROTOCOL_EXTENDED_SETTINGS_UNSUPPORTED'
    assert [x[0] for x in fake.calls]==['get_configs']
    assert store.get_binding(conn,'source-a')['binding_revision']==binding['binding_revision']


def test_invalid_mutation_material_cannot_fallback_to_valid_uri(monkeypatch):
    conn,_,fake,target=setup(monkeypatch)
    target['xray_config']='not a supported config: fixture-secret'
    monkeypatch.setattr(service,'_refresh_with_material',lambda *a,**kw:pytest.fail('Must not apply invalid extended material'))
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['outcome']=='unconfirmed' and result['last_good_retained']
    assert store.get_binding(conn,'source-a')['applied_protocol']=='hysteria2'
    assert 'fixture-secret' not in json.dumps(result)


def test_unexpected_apply_exception_is_secret_safe_and_unconfirmed(monkeypatch):
    conn,_,fake,_=setup(monkeypatch)
    def broken(*a, **kw):
        raise RuntimeError('private-configuration-and-credential')
    monkeypatch.setattr(service,'_refresh_with_material',broken)
    result=service.execute_provider_operation('source-a','protocol',protocol='trojan',_adapter=fake)
    assert result['outcome']=='unconfirmed' and result['last_good_retained']
    assert result['error_code']=='PROVIDER_OPERATION_FAILED'
    assert 'private-configuration' not in json.dumps(result)
    assert store.get_binding(conn,'source-a')['applied_protocol']=='hysteria2'


@pytest.mark.parametrize('profile',profiles.PROFILES,ids=lambda p:p.wire_id)
def test_actual_client_maps_protocol_at_http_boundary(profile):
    import httpx
    from fwrouter_api.adapters.stealthsurf import StealthSurfClient
    calls=[]
    def handler(request):
        calls.append(request)
        data=[{'id':1234,'protocol':profile.wire_id}] if request.method=='GET' else {'protocol':profile.wire_id}
        return httpx.Response(200,json={'status':True,'statusCode':200,'data':data})
    client=StealthSurfClient('fixture-key-'+profile.key,transport=httpx.Client(transport=httpx.MockTransport(handler)))
    try:
        assert client.get_configs(1234,budget=RequestBudget(1,2))[0]['protocol']==profile.key
        assert client.change_protocol(1234,6,profile.key,budget=RequestBudget(1,2))['protocol']==profile.key
        assert json.loads(calls[-1].content)['protocol']==profile.wire_id
        assert len(calls)==2
    finally:
        client.close()


def test_standard_structured_material_can_change_but_unknown_extended_state_cannot():
    material=json.dumps({'outbounds':[{'protocol':'trojan','settings':{'servers':[{'address':'vpn.example.test','port':443,'password':'fixture'}]},'streamSettings':{'security':'tls','network':'tcp'}}]})
    current={'protocol':'trojan','xray_config':material,'is_extended_settings_enabled':False}
    profiles.validate_change_preflight('hysteria2',current)
    current.pop('is_extended_settings_enabled')
    with pytest.raises(ProviderError,match='PROVIDER_PROTOCOL_EXTENDED_SETTINGS_UNSUPPORTED'):
        profiles.validate_change_preflight('hysteria2',current)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("verified", id="True"),
        pytest.param("refused", id="False"),
        "observed-after-readback", "status-after-readback", "status-after-refusal",
        "applied-revision-after-readback", "publication-error",
    ],
)
def test_same_protocol_noop_requires_fresh_local_readback_without_provider_http(monkeypatch, case):
    from contextlib import contextmanager

    from fwrouter_api.adapters import xray_common
    from fwrouter_api.services import logical_topology, runtime_adapters, server_ping
    from fwrouter_api.services.vpn_auto_selection_state import advance_selection_revision

    conn, _, fake, _ = setup(monkeypatch)
    selection_revision = advance_selection_revision(conn)
    assert selection_revision is not None
    source_ref = "source-a"
    if case == "verified":
        conn.execute("UPDATE provider_bindings SET last_outcome=NULL WHERE source_ref=?", (source_ref,))
    before = store.get_binding(conn, source_ref)
    logical_id = before["logical_server_id"]
    runtime_name, member_runtime_name = "provider-group-runtime", "provider-member-runtime"
    member_id = service.provider_runtime_member_id(before, 900, "hysteria2")
    conn.execute("INSERT INTO servers (server_id, server_name) VALUES (?, ?)", (logical_id, runtime_name))
    conn.execute("INSERT INTO logical_server_members VALUES (?, ?, ?, 1)", (logical_id, member_id, member_runtime_name))
    monkeypatch.setattr(logical_topology, "db_session", service.db_session)

    steps, observed_owner, operation_outcomes = [], [], []
    fake.record_operation_outcome = operation_outcomes.append
    refused = case in {"refused", "status-after-refusal"}

    def publish_newer_test_state():
        if case == "observed-after-readback":
            store.record_config(conn, source_ref, before["binding_revision"], {
                "server_id": 900, "location_id": 6, "protocol": "hysteria2",
            }, observed_at=before["observed_at"] + 1)
        elif case in {"status-after-readback", "status-after-refusal"}:
            conn.execute("UPDATE provider_bindings SET last_outcome='partial' WHERE source_ref=?", (source_ref,))
        elif case == "applied-revision-after-readback":
            conn.execute("UPDATE provider_bindings SET applied_revision=NULL WHERE source_ref=?", (source_ref,))
        observed_owner.append(store.get_binding(conn, source_ref))

    class Runtime:
        def get_logical_group_state(self, target):
            assert target == runtime_name
            steps.append("group")
            if case == "status-after-refusal":
                publish_newer_test_state()
            return {
                "ok": True, "logical_runtime_target": target,
                "effective_member_runtime_identity": "old-member" if refused else member_runtime_name,
            }

    def check_delay(target, *, source, checked_by, expected_selection_revision, _runtime):
        assert (target, source, checked_by) == (logical_id, "provider_validation", "provider_generation")
        assert expected_selection_revision == selection_revision
        assert _runtime.owner[0] == "provider-noop-test"
        steps.append("probe")
        publish_newer_test_state()
        return {
            "ok": True, "server_id": logical_id, "runtime_target": runtime_name,
            "runtime_adapter_id": _runtime.owner[0], "active_member_id": member_id,
            "active_member_runtime_name": member_runtime_name,
        }

    @contextmanager
    def writer_guard(*, timeout_seconds):
        assert timeout_seconds == 5.0
        steps.append("writer")
        yield

    def unexpected_refresh(*_args, **_kwargs):
        pytest.fail("A same-protocol no-op must not refresh provider material")

    monkeypatch.setattr(runtime_adapters, "_RUNTIME_ADAPTER_REGISTRY", [])
    runtime_adapters.register_runtime_adapter(runtime_adapters.RuntimeAdapterRegistration(
        role=runtime_adapters.RUNTIME_ROLE_VPN_DATAPLANE,
        adapter_id="provider-noop-test",
        capabilities=frozenset({runtime_adapters.RUNTIME_CAPABILITY_LOGICAL_GROUP_STATE}),
        priority=0,
        replacement_targets=frozenset(),
        resolver=lambda: {"ready": True, "lifecycle_mode": "managed"},
        operations_factory=lambda _: Runtime(),
    ))
    monkeypatch.setattr(server_ping, "check_server_delay", check_delay)
    monkeypatch.setattr(xray_common, "xray_writer_guard", writer_guard)
    monkeypatch.setattr(service, "_refresh_with_material", unexpected_refresh)
    if case == "publication-error":
        conn.execute("""
            CREATE TEMP TRIGGER fail_noop_outcome BEFORE UPDATE OF last_outcome ON provider_bindings
            WHEN NEW.last_outcome = 'noop'
            BEGIN SELECT RAISE(ABORT, 'fixture-publication-error'); END
        """)
    expected = {
        "verified": ("noop", None),
        "refused": ("failed", "PROVIDER_MEMBER_READBACK_UNCONFIRMED"),
        "publication-error": ("failed", "PROVIDER_OPERATION_FAILED"),
    }.get(case, ("deferred", "PROVIDER_BINDING_REVISION_CONFLICT"))

    with service.provider_operation_reservation_already_owned():
        result = service.execute_provider_operation(source_ref, "protocol", protocol="hysteria2", _adapter=fake)

    assert result["ok"] is (case == "verified")
    assert bool(result.get("runtime_verified")) is (case == "verified")
    assert (result["outcome"], result.get("error_code")) == expected
    assert operation_outcomes == [expected[0]]
    assert fake.calls == [] and steps == (["group", "writer"] if refused else ["group", "probe", "writer"])
    current = store.get_binding(conn, source_ref)
    if case in {"verified", "refused"}:
        assert current == {**before, "last_outcome": expected[0]}
        if case == "verified":
            assert result["changed"] is False
    else:
        assert current == observed_owner[0]
        assert result["last_good_retained"] is True and result["mutation_attempted"] is False
    assert "fixture-publication-error" not in repr(result)


def test_provider_vless_unknown_uri_option_rejects_without_echoing_material():
    with pytest.raises(ProviderError,match='PROVIDER_PROTOCOL_VALIDATION_FAILED'):
        profiles.parse_material('vless',{'connection_url':'vless://id@node.example:443?security=tls&unsupported=secret-option'})


def test_provider_json_cannot_publish_a_subset_with_unsupported_outbounds():
    material=json.dumps({'outbounds':[{'protocol':'trojan','settings':{'servers':[{'address':'edge.example','port':443,'password':'fixture'}]},'streamSettings':{'security':'tls'}},
                                    {'protocol':'unsupported-tunnel','settings':{'secret':'private'}}]})
    with pytest.raises(ProviderError):
        profiles.parse_material('trojan',{'xray_config':material})


def _stealthsurf_vless_server_config(*, service_name='grpc', client_seed='0123456789abcdef'):
    identity='11111111-2222-4333-8444-555555555555'
    public_key='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
    short_id='a1b2c3d4'
    uri=(f'vless://{identity}@edge.example:443?security=reality&type=grpc&pbk={public_key}'
         f'&sid={short_id}&serviceName={service_name}&spx=%2F&seed={client_seed}&fp=chrome')
    core={'dns':{'queryStrategy':'UseIP','servers':[]},'inbounds':[{'port':443,'protocol':'vless','settings':{'decryption':'none','clients':[{'id':identity,'email':'fixture','seed':client_seed}]},
                       'streamSettings':{'network':'grpc','security':'reality','grpcSettings':{'serviceName':service_name},
                                         'realitySettings':{'privateKey':'server-private-key','serverNames':['unpublished.example'],
                                                            'shortIds':[short_id]}}}],
          'log':{'loglevel':'warning'},'outbounds':[{'protocol':'freedom','tag':'direct'},{'protocol':'blackhole','tag':'block'}],
          'policy':{'levels':{},'system':{}},'routing':{'domainStrategy':'AsIs','rules':[
              {'type':'field','protocol':['bittorrent'],'outboundTag':'block'},
              {'type':'field','domain':['domain:gemini.example'],'outboundTag':'direct'}]}}
    envelope={'public_key':public_key,'port':443,'random_id':'fixture-random-id','xray_config':core,
              'custom_dns_url':None,'dns_preset':None,'is_warp_enabled':False,'is_reality_disabled':False,
              'is_sni_changed':False,'is_sni_disabled':True,'is_family_filter_enabled':False,
              'is_block_bittorrent':False,'is_pass_all_traffic_through_vpn':False,'is_xhttp_enabled':False,
              'is_grpc_enabled':True,'is_grpc_multi_enabled':False,'is_fingerprint_randomized':False,
              'is_loopbacks_enabled':False}
    # The observed profile intentionally disables SNI at the provider.
    core['inbounds'][0]['streamSettings']['realitySettings']['serverNames']=['']
    return {'protocol':'vless','is_extended_settings_enabled':True,'xray_config':json.dumps(envelope),
            'connection_url':uri}, identity


def test_stealthsurf_vless_server_envelope_uses_only_matching_client_uri():
    config, _identity=_stealthsurf_vless_server_config()
    parsed=profiles.parse_material('vless',config)
    assert parsed.ok and len(parsed.servers)==1
    raw=parsed.servers[0].raw
    assert raw['_fwrouter_uri_query']['seed']=='0123456789abcdef'
    assert raw['_fwrouter_provider_metadata']=={
        'vless_seed':'0123456789abcdef','seed_semantics':'opaque_compatibility_metadata'}
    assert raw['network']=='grpc' and raw['security']=='reality'
    assert 'routing' not in raw and 'dns' not in raw and 'policy' not in raw
    from fwrouter_api.services.mihomo_config_proxies import _project_native_proxy
    native=_project_native_proxy(raw)
    assert not any(key.startswith('_fwrouter') for key in native)
    assert native['network']=='grpc' and native['reality-opts']['public-key']=='AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'


@pytest.mark.parametrize('mutation', ['identity','port','public_key','short_id','service_name','seed','transport',
                                     'extra_outbound','server_testseed','client_testseed','client_flow','server_security_option',
                                     'outer_flow','unknown_root','empty_server_names','unexpected_server_name',
                                     'changed_outer_flag','grpc_authority','grpc_multi_mode','duplicate_query',
                                     'service_alias_mismatch'])
def test_stealthsurf_vless_server_envelope_rejects_uri_or_schema_mismatch(mutation):
    config, _identity=_stealthsurf_vless_server_config()
    if mutation in {'identity','port','public_key','short_id','service_name','seed','transport',
                    'duplicate_query','service_alias_mismatch'}:
        uri=config['connection_url']
        replacements={'identity':('11111111-2222-4333-8444-555555555555','99999999-2222-4333-8444-555555555555'),
                      'port':(':443?',':444?'),'public_key':('pbk=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA','pbk=other-key'),
                      'short_id':('sid=a1b2c3d4','sid=deadbeef'),'service_name':('serviceName=grpc','serviceName=other'),
                      'seed':('seed=0123456789abcdef','seed=fedcba9876543210'),
                      'transport':('type=grpc','type=ws')}
        if mutation == 'duplicate_query':
            config['connection_url']=uri+'&type=grpc'
        elif mutation == 'service_alias_mismatch':
            config['connection_url']=uri+'&grpc-service-name=other'
        else:
            old,new=replacements[mutation]
            config['connection_url']=uri.replace(old,new,1)
    else:
        envelope=json.loads(config['xray_config'])
        core=envelope['xray_config']
        if mutation=='extra_outbound':
            core['outbounds'].append({'protocol':'vless','tag':'client'})
        elif mutation=='server_testseed':
            core['inbounds'][0]['settings']['testseed']=[1]
        elif mutation=='client_testseed':
            core['inbounds'][0]['settings']['clients'][0]['testseed']=[1]
        elif mutation=='client_flow':
            core['inbounds'][0]['settings']['clients'][0]['flow']='xtls-rprx-vision'
        elif mutation=='server_security_option':
            core['inbounds'][0]['streamSettings']['realitySettings']['mldsaSeed']='hidden'
        elif mutation=='outer_flow':
            envelope['flow']='xtls-rprx-vision'
        elif mutation=='unknown_root':
            core['clientTransportHint']='vision'
        elif mutation=='empty_server_names':
            core['inbounds'][0]['streamSettings']['realitySettings']['serverNames']=[]
        elif mutation=='unexpected_server_name':
            core['inbounds'][0]['streamSettings']['realitySettings']['serverNames']=['different.example']
        elif mutation=='changed_outer_flag':
            envelope['is_xhttp_enabled']=True
        elif mutation=='grpc_authority':
            core['inbounds'][0]['streamSettings']['grpcSettings']['authority']='authority.example'
        elif mutation=='grpc_multi_mode':
            core['inbounds'][0]['streamSettings']['grpcSettings']['multiMode']=True
        config['xray_config']=json.dumps(envelope)
    with pytest.raises(ProviderError,match='PROVIDER_PROTOCOL_VALIDATION_FAILED'):
        profiles.parse_material('vless',config)


@pytest.mark.parametrize('query', ['spx=%2Ffoo','spx=%2F&security=tls','seed=0123456789abcdef&security=reality&type=tcp',
                                   'seed=not-a-seed&security=reality&type=grpc',
                                   'seed=0123456789abcdef&security=reality&type=grpc&flow=xtls-rprx-vision'])
def test_vless_seed_and_spx_are_only_accepted_for_observed_runtime_semantics(query):
    from fwrouter_api.adapters.subscription import parse_subscription_payload
    result=parse_subscription_payload(f'vless://11111111-2222-4333-8444-555555555555@edge.example:443?{query}')
    assert not result.ok
