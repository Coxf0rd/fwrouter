# External Connections

External connections are user-managed systems that FWRouter can display, call, or use without owning their lifecycle. Add them in UI through `Settings -> Connections -> Add connection`.

Connections are persisted in the `external_connections` registry table. `settings.custom_external_systems` is a compatibility response/legacy-migration shape, not a storage source for new writes; saving ordinary display settings must not create or delete registered connections. Each connection has a stable `connection_id`; `system_id` remains a compatibility/display identifier.

## Developer Workflow

Use this flow when you add a new external service, client, or runtime to a FWRouter installation.

1. Create a UI record in `Settings -> Connections`.
   The record is the stable contract anchor. Pick the role first: management API client, VPN module, network source, or display-only entry.
2. Copy the generated JSON contract from the connection details modal or call:

   ```text
   GET /api/v2/ui/external-connections/<connection-id>/contract
   ```

3. Configure the external system manually using the contract values:
   `connection_id`, `requested_by`, `collector`, endpoints, capabilities, and collector rules.
4. Decide how FWRouter receives state:
   use `api_push` when the external system can call FWRouter on changes, `http_poll`/`file_read`/`command_probe` only when FWRouter must fetch state itself.
5. Test collection without applying traffic:

   ```text
   POST /api/v2/ui/external-connections/<connection-id>/collect
   Body: {"dry_run": true}
   ```

6. Apply mutable changes through the connection details modal or:

   ```text
   PATCH /api/v2/ui/external-connections/<connection-id>
   ```

   If the type or replacement target is wrong, delete and recreate the record. Those fields define the integration contract.

The external system is still owned by the developer or operator. FWRouter does not install it, restart it, reload it, or rewrite its config unless a dedicated managed runtime exists for that module.

## Connection Types

- `external_management`
  External automation calls FWRouter API. It does not carry traffic. Many management clients may be registered. Logs update last-seen/action context, but logs are not the source of truth.
- `external_vpn_module`
  A user-managed runtime may supply either a transparent VPN contour or an explicit-client replacement. The registry writer permits only one enabled external claim per replacement target, independently of selection or health. For claim validation, a blank target counts as `mihomo` only if a transparent port field is set. The runtime registry can have several implementations but resolves one descriptor at a time for each role; this is not support for multiple concurrent egresses.
- `external_network_source`
  External system describes client inventory, interface, or CIDR. Multiple connections of the same provider are allowed; their IDs, collector state, generated state, and imported subject prefixes must stay independent.
- `display_only`
  External object shown in the admin panel without API or dataplane behavior.

`external` and `custom` mean the same lifecycle in this context: the user owns the runtime. `custom` means a persisted registry connection. Provider contracts such as Tailscale may be registered in `fwrouter_api.services.external_provider_registry`, but a concrete connection instance should exist only after UI/API creation or a one-time migration of an existing installation.

## Machine-readable roles

Read `data.contract` from preview or the saved contract endpoint. The same object is available as `external_connection.api_guide`. Version 1 derives `role` and `operations` from the connection type, registered runtime target and explicit accounting selection. Use `connection_id` for identity. Changing a label, provider name, display tag or advertised capability cannot grant operations. Discovery alone creates no registration.

| Connection | Role | Service implementation | Adapter-dependent work |
| --- | --- | --- | --- |
| Management | `management_client` | Call the HTTP API from your own client | No service-specific adapter required |
| VPN, transparent target | `vpn_dataplane` | Expose transparent ports and optionally send counters or VPN response evidence | Selector failover |
| VPN, explicit-client target | `explicit_client_runtime` | Expose client endpoints and optionally send counters | Client management |
| Network source | `network_source` | Describe the network and optionally send counters | Importing subjects |
| Network source with `accounting_source=true` | `traffic_accounting` | Serve complete snapshots and monthly data | A registered metrics adapter is required |
| Display entry | `display_only` | No API or collector operations | None |

`adapter_operations` maps each extension to its adapter family. It does not claim that a compatible implementation is installed. Use the existing [adapter SDK](../backend/fwrouter_api/adapters/README.md) only for the behavior you need. `delivery` describes who initiates collection, its mode and cadence, and whether a non-dry collector is configured to apply traffic. `api_push` has no generic inbound inventory endpoint. For ordinary counter submissions use the role's `traffic_accounting.body` with `use_script=false`, even when the status collector runs separately. A selected accounting owner blocks all direct submissions.

`api_access.grants_access` is always false. A registered connection never creates an API client, binds credentials or grants scopes. Management clients can use `api_access.registry_routes` to discover the two separately scoped routes. An integration credential uses loopback without an Origin header. The event reader requires `events.read`. The client-list settings PATCH requires `ui.client-list.write` and a current If-Match validator. Neither scope covers routing, selector jobs or traffic collection. The management examples describe request attribution only. The API and its route-specific admission rules remain authoritative.

## Runtime And Generated State

The persistent registry is the only source of concrete external connection instances. Provider contracts are capabilities; they do not create runtime state by themselves. Generic subject taxonomy exposes only generic external subject classes such as `external_network_client` and `explicit_external_client`; concrete provider fields stay in provider registry contracts, adapter/parser code, or subject metadata/detail.

Per-connection generated state lives in `external_connection_generated_state` and is keyed only by `connection_id`. Creating or updating a connection regenerates that row idempotently. Deleting a connection cascade-deletes the generated row, clears that connection's collector scheduler state and scoped live-probe cache, and invalidates the affected role's selection cache when applicable. Cache invalidation is local to the API process, not a cross-process freshness guarantee.

External ingress inventory is also instance-scoped. A provider discovery request is resolved to enabled `external_network_source` connections with matching `runtime_type`; if no such connection exists, FWRouter returns a warning and does not run a provider probe or import subjects. Imported external-ingress subjects use a `connection_id`-scoped subject prefix and store `metadata.connection_id`, so two connections of the same provider do not share subjects or stale-state decisions.

Saving UI display settings, including visibility, must not create, remove, or overwrite `external_connections`. Settings responses may include `custom_external_systems` for compatibility, but that shape is derived from the registry.

## Data Delivery

Active integrations can declare `integration_mode`. Display-only connections never run a manual or scheduled collector.

- `api_push`
  The external system sends updates to FWRouter API when its state changes. The backend does not poll. This is the default.
- `http_poll`
  FWRouter manually or periodically reads JSON from an HTTP endpoint.
- `command_probe`
  FWRouter runs an allowlisted `script_id` without shell. Arbitrary commands from UI are not allowed.
- `file_read`
  FWRouter reads a JSON file below `/var/lib/fwrouter-v2/external-collectors/`.

`refresh_mode` controls when collection runs:

- `on_change` - external push only, no background polling.
- `manual` - collector runs only through API/UI manual refresh.
- `interval` - backend scheduler runs the collector by `collector_config.interval_seconds`, clamped to 30–86400 seconds. If omitted, the default is 60 seconds for an explicitly selected accounting source and 300 seconds otherwise. Successful ticks are not logged; failures are deduped.

Manual check:

```text
POST /api/v2/ui/external-connections/<connection-id>/collect
Body: {"dry_run": true}
```

Collector execution rules:

- `api_push` always uses `refresh_mode=on_change`; the backend does not poll it.
- `manual` runs only from UI/API.
- The scheduler tracks due time by `connection_id` using monotonic time. It skips disabled connections and ordinary interval connections whose visibility is explicitly `false`. Hiding an enabled interval accounting owner (`accounting_source: true`) does not unschedule it. A collector that returns a failure result does not cancel another due connection.
- Ordinary HTTP and file responses are limited to 256 KiB and must be JSON objects or lists. `file_read` can read only under `/var/lib/fwrouter-v2/external-collectors/`.
- The accounting snapshot path is separate: an enabled interval HTTP external network source must have traffic ingestion enabled and a registered metrics adapter. Only its admitted literal loopback HTTP endpoint and adapter-defined snapshot path use the 2 MiB limit, with a 1–5 second total request budget and no proxy or redirects. Accounting also requires a validated complete snapshot; the generic JSON example below is not that contract.
- `command_probe` runs only an allowlisted `script_id` with structured arguments, without a shell. Its JSON stdout uses the script runner and timeout, not the HTTP/file body limit.
- `dry_run` can read a source, run an allowlisted script, and log a failure. It does not ingest traffic or record a successful heartbeat. Traffic ingestion requires `collector_config.apply_traffic=true` and a non-dry run.

## Field Reference

Common accepted fields:

```json
{
  "system_id": "external-vpn-provider-a",
  "connection_id": "external-vpn-provider-a",
  "label": "External VPN Provider A",
  "connection_type": "external_vpn_module",
  "location": "host",
  "address": "127.0.0.1",
  "runtime_type": "provider-a",
  "replacement_target": "mihomo",
  "integration_mode": "api_push",
  "refresh_mode": "on_change",
  "endpoints": {},
  "capabilities": {},
  "collector_config": {}
}
```

Allowed `location`: `docker`, `host`, `ip`, `manual`.

A replacement target may be blank or registered for the `vpn_dataplane` or `explicit_client_runtime` role. Built-in targets are `mihomo` and `xray`. An unregistered target is rejected on creation. A stored target whose adapter is no longer available remains visible as `unsupported` with no operations. For selection, the Mihomo resolver treats a legacy blank target as `mihomo` and still requires both valid transparent ports and its runtime readiness check; HTTP/SOCKS endpoints alone do not qualify. `xray` is only the explicit-client replacement contract. Its resolver checks for a configured controller or health-check URL, not reachability, egress, or authority to manage the runtime.

Allowed `endpoints` keys:

```text
controller_url, http_proxy_url, socks_proxy_url, tcp_redir_port, udp_tproxy_port,
full_tcp_redir_port, full_udp_tproxy_port, healthcheck_url, selector_state_url,
selector_failover_url, client_inventory_url, subscription_base_url, traffic_stats_url,
client_api_url, reload_url, interface_name, client_cidr
```

Allowed `capabilities` keys:

```text
supports_tcp, supports_udp, supports_transparent_proxy, supports_http_proxy,
supports_socks_proxy, supports_selector_api, supports_client_inventory,
supports_client_api, supports_subscription_api, supports_traffic_stats,
supports_reload
```

For `external_vpn_module`, Watchdog uses the external selector only when
`capabilities.supports_selector_api=true` and both selector URLs are configured.
The GET response must be an object. If supplied, `ok` must be the boolean
`true`. `selection_mode` (legacy `mode`) is `auto` or `manual` with a
non-empty string `active_target_id` (legacy `active_server_id` or `active`).
`none` is a disabled selector with no target; `manual` is read-only. Conflicting
aliases are invalid. The connection's system ID identifies the dataplane in
diagnostics, not its selected target.

The failover POST retains `apply`, `reason`, `requested_by`,
`exclude_target_id`, `candidate_limit`, and `timeout_ms`. A successful reply
requires boolean `ok: true`, boolean `applied`, and a target
(`selected_target_id`, `active_after`, or legacy `target_id`).
An apply is confirmed only when the existing GET after the POST reports the
new target in a ready automatic selector. A no-op reports `applied: false`
and confirms the same target before and after; `noop`, if supplied, must be
boolean. In a preview, `selected_target_id` and legacy `target_id` describe
the candidate and must agree when both are given. If the reply also includes
`active_after`, it must match the pre-preview active target. A reply with only
`active_after` can still supply a legacy candidate. The existing GET must
report the original active target. A preview is always a dry run, even when
the candidate is already active and the reply says `noop: true`.
Invalid, refused or unconfirmed replies remain failures. FWRouter does not
retry the POST or echo its raw response. This readback does not establish
traffic delivery or authorize Core or Mihomo to switch on behalf of the
external owner.

Allowed `collector_config` base keys:

```text
payload_adapter, interval_seconds, timeout_seconds, apply_traffic, accounting_source, trigger
```

`accounting_source` is a boolean and only one connection can own traffic accounting.
`trigger` is accepted on input for compatibility. Its supplied value is ignored; the effective trigger is derived from integration and refresh mode.

Mode-specific `collector_config` keys:

`payload_adapter` selects a registered `external.payload` decoder for pull modes. The default `standard_json` preserves the current object shape. A decoder may normalize a service-specific client list, but it cannot change the connection role, authorization or traffic ownership.

```text
http_poll: url, status_url, data_url
command_probe: script_id, extra_args
file_read: path
api_push: no mode-specific keys
```

Immutable after creation: `connection_id`, `connection_type`, `replacement_target`.

Editable after creation: `label`, `location`, `address`, `runtime_type`, `endpoints`, `capabilities`, `integration_mode`, `refresh_mode`, `collector_config`, `description`.

## Registration And Updates

Ask the backend to validate and normalize a draft before saving it:

```text
POST /api/v2/ui/external-connections/preview
```

Preview requires a draft `connection_id`. It validates the draft without saving it, looking up the active runtime, or probing endpoints, even if the ID already belongs to a saved connection. It does not reserve a replacement target or replace validation on save:

```json
{
  "connection_id": "headscale-preview",
  "label": "Headscale",
  "connection_type": "external_network_source",
  "location": "host",
  "runtime_type": "headscale",
  "integration_mode": "http_poll",
  "refresh_mode": "interval",
  "endpoints": {
    "client_inventory_url": "https://headscale.invalid/clients"
  },
  "collector_config": {
    "url": "https://headscale.invalid/status",
    "interval_seconds": 300,
    "timeout_seconds": 5,
    "apply_traffic": false
  }
}
```

HTTP 200 with top-level `ok: true` means the draft was normalized. An accounting draft also checks the installed metrics descriptor and the configured loopback origin without contacting the service. An incompatible pair reports `compatible_metrics_endpoint` in the missing fields. Saving still checks exclusive ownership. Check `data.validation.ok` and `data.validation.readiness` for completeness (`ready` or `incomplete`). A saved connection can separately report `active` when its `connection_id` matches the selected runtime descriptor. Neither a ready draft nor that selection proves traffic delivery or grants runtime management authority.

To create with `POST /api/v2/ui/external-connections`, omit both `connection_id` and `id`; the backend allocates the ID. `PUT /api/v2/ui/external-connections/<connection-id>` creates or fully replaces the record at that path. `PATCH` on the same path updates an existing record only. `system_id` is a mutable display identifier, not the connection's identity.

External management client example:

```json
{
  "connection_id": "home-assistant",
  "system_id": "home-assistant",
  "label": "Home Assistant",
  "connection_type": "external_management",
  "location": "ip",
  "address": "http://192.168.1.20:8123",
  "runtime_type": "home-assistant",
  "integration_mode": "api_push",
  "refresh_mode": "on_change",
  "endpoints": {
    "controller_url": "http://192.168.1.20:8123"
  },
  "capabilities": {
    "supports_selector_api": true
  },
  "collector_config": {
    "interval_seconds": 300,
    "timeout_seconds": 5,
    "apply_traffic": false
  }
}
```

External VPN module example:

```json
{
  "connection_id": "sing-box-runtime",
  "system_id": "sing-box-runtime",
  "label": "Sing-box runtime",
  "connection_type": "external_vpn_module",
  "location": "host",
  "address": "127.0.0.1",
  "runtime_type": "sing-box",
  "replacement_target": "mihomo",
  "integration_mode": "api_push",
  "refresh_mode": "on_change",
  "endpoints": {
    "tcp_redir_port": "16080",
    "udp_tproxy_port": "16081",
    "healthcheck_url": "http://127.0.0.1:9090/health",
    "selector_state_url": "http://127.0.0.1:9090/selector",
    "selector_failover_url": "http://127.0.0.1:9090/selector/failover"
  },
  "capabilities": {
    "supports_tcp": true,
    "supports_udp": true,
    "supports_transparent_proxy": true,
    "supports_traffic_stats": true
  },
  "collector_config": {
    "interval_seconds": 300,
    "timeout_seconds": 5,
    "apply_traffic": false
  }
}
```

External network source example:

```json
{
  "connection_id": "headscale",
  "system_id": "headscale",
  "label": "Headscale",
  "connection_type": "external_network_source",
  "location": "host",
  "address": "127.0.0.1:8080",
  "runtime_type": "headscale",
  "integration_mode": "http_poll",
  "refresh_mode": "interval",
  "endpoints": {
    "client_inventory_url": "http://127.0.0.1:8080/clients",
    "healthcheck_url": "http://127.0.0.1:8080/health"
  },
  "capabilities": {
    "supports_client_inventory": true
  },
  "collector_config": {
    "url": "http://127.0.0.1:8080/status",
    "interval_seconds": 300,
    "timeout_seconds": 5,
    "apply_traffic": false
  }
}
```

Save:

```text
PUT /api/v2/ui/external-connections/<connection-id>
```

Patch allowed fields:

```text
PATCH /api/v2/ui/external-connections/<connection-id>
```

After creation, `connection_id`, `connection_type`, and `replacement_target` are immutable because they define the contract. `system_id` is a compatibility/display identifier and must not be used as identity for new integrations. Delete and recreate the record to change immutable fields. Editable fields are label, `system_id`, location/address, runtime_type, endpoints, capabilities, integration/refresh mode, and collector_config. Rejected payloads return `ok=false` with field-level details in `error.fields`.

Delete a custom record:

```text
DELETE /api/v2/ui/external-connections/<connection-id>
```

Auto-discovered records, such as a discovered external network source, are not deleted through this endpoint. Hide them in UI; they disappear when the underlying runtime data disappears.

Validation failure shape:

```json
{
  "ok": false,
  "error": {
    "code": "INVALID_EXTERNAL_CONNECTION",
    "message": "External connection payload failed validation.",
    "fields": {
      "collector_config.url": "required"
    }
  }
}
```

Generic collector payload example (not an accounting snapshot):

```json
{
  "status": "ok",
  "details": {},
  "clients": [
    {
      "id": "stable-client-id",
      "label": "Laptop",
      "address": "100.64.1.20",
      "metadata": {}
    }
  ],
  "traffic_samples": [
    {
      "counter_key": "external:client:vpn",
      "subject_id": "lan:aa-bb",
      "path": "vpn",
      "rx_bytes": 0,
      "tx_bytes": 0,
      "metadata": {}
    }
  ]
}
```

In this pass the collector applies traffic samples only when `collector_config.apply_traffic=true` and the run is not `dry_run`. Automatic import of new `subjects` from `clients` is intentionally not enabled yet: it affects routing and needs a separate explicit provider contract.

## External Management API

Use this for Home Assistant, scripts, bots, dashboards, or any client that changes FWRouter intent.

A UI-created record gets stable identity values:

```json
{
  "connection_id": "<connection-id>",
  "requested_by": "external_client:<connection-id>",
  "collector": "external_connection:<connection-id>"
}
```

Custom records may also declare `replacement_target`:

- `mihomo`: the external VPN module is intended to replace the managed Mihomo VPN dataplane. This is active when the module has working transparent TCP redir and UDP TProxy endpoints.
- `xray`: the external runtime is registered as an explicit-client runtime replacement contract. This is a generic role marker for a user-managed client core; FWRouter exposes the JSON contract, identity and traffic accounting hooks, but does not automatically proxy built-in `/xray/*` API calls to it without a dedicated compatible adapter.

The full JSON contract for a registered UI/API-created record is available through:

```text
GET /api/v2/ui/external-connections/<connection-id>/contract
```

Required attribution for management API calls:

```json
{
  "requested_by": "external_client:my-automation",
  "management_context": {
    "source_type": "external_client",
    "client_name": "my-automation",
    "channel": "local_api",
    "action": "set_global_mode:vpn",
    "actor": "operator"
  }
}
```

Useful endpoints:

- `POST /api/v2/routing/global`
  Body: `{"mode":"direct|selective|vpn", ...attribution}`
- `POST /api/v2/selector/vpn-auto/switch`
  Body: `{"confirm_switch":true, ...attribution}`
- `POST /api/v2/routing/global/fixed-server`
  Body: `{"server_id":"<server-id>", "confirm_switch":true, ...attribution}`
- `DELETE /api/v2/routing/global/fixed-server?confirm_switch=true&requested_by=external_client:<name>&management_client_name=<name>&management_action=<action>`

See `EXTERNAL_MANAGEMENT.md` for curl examples.

## External VPN Module Contract

Use this when an external runtime should replace managed Mihomo as VPN egress. FWRouter does not install, restart, reload, or configure that runtime.

Required endpoints:

```json
{
  "tcp_redir_port": "16080",
  "udp_tproxy_port": "16081"
}
```

Optional endpoints:

```json
{
  "full_tcp_redir_port": "16082",
  "full_udp_tproxy_port": "16083",
  "healthcheck_url": "http://127.0.0.1:9090/health",
  "controller_url": "http://127.0.0.1:9090",
  "client_inventory_url": "http://127.0.0.1:9090/clients",
  "subscription_base_url": "http://127.0.0.1:9090/sub",
  "traffic_stats_url": "http://127.0.0.1:9090/stats",
  "reload_url": "http://127.0.0.1:9090/reload"
}
```

Activation rules:

- the UI connection type must be `external_vpn_module`;
- the connection must be visible;
- `tcp_redir_port` and `udp_tproxy_port` must be present;
- if `healthcheck_url` is set, it must return HTTP success and JSON status like `ok`, `ready`, `running`, `healthy`, or `degraded`;
- if `healthcheck_url` is absent, FWRouter checks that `127.0.0.1:<tcp_redir_port>` accepts TCP connections.

HTTP/SOCKS fields such as `http_proxy_url` and `socks_proxy_url` may be documented in the JSON contract, but the transparent nft dataplane does not use them.

An external VPN module does not have to be Mihomo or Xray. FWRouter treats it as the `external_vpn_module` role: when it provides transparent TCP redirect and UDP TProxy endpoints, the backend can use it as a VPN egress adapter without provider-specific code.

If the external runtime reports traffic accounting itself, the sample should be bound to the UI record:

```json
{
  "requested_by": "external_client:<connection-id>",
  "collector": "external_connection:<connection-id>",
  "use_script": false,
  "samples": [
    {
      "counter_key": "<connection-id>:<subject-id>:vpn",
      "subject_id": "<existing-fwrouter-subject-id>",
      "path": "vpn",
      "rx_bytes": 0,
      "tx_bytes": 0,
      "metadata": {
        "connection_id": "<connection-id>",
        "connection_type": "external_vpn_module",
        "source": "external_runtime_api"
      }
    }
  ]
}
```

The backend validates `metadata.connection_id` against `Settings -> Connections`. An external collector ID and an explicit sample ID must agree. Disabled, unknown, management and display-only connections cannot submit samples. The backend derives the stored role and type from the registry. Legacy `external_system_id` may still appear in stored/enriched metadata for compatibility, but it is not accepted as input identity.

Traffic accounting samples from external systems are not watchdog health signals by default. A registered `vpn_dataplane` reporting actual responses on the VPN path can supply fallback evidence in sample metadata.

```json
{
  "metadata": {
    "watchdog_signal": "adapter_response",
    "connection_type": "external_vpn_module"
  }
}
```

Other roles cannot claim a response signal. The legacy signal name `external_vpn_module_response` follows the same rule. Generic external samples cannot assert `watchdog_signal=dataplane` or claim the native `nftables` source. The existing validated accounting snapshot path preserves native counter evidence.

Watchdog uses the active VPN dataplane adapter, not a hardcoded runtime name. When a ready `external_vpn_module` is the active adapter, watchdog can treat its authoritative traffic samples as runtime evidence and will not call Mihomo selector APIs. Automatic server failover is still adapter-specific: managed Mihomo can switch `vpn-auto`; an external runtime needs its own compatible failover/selector adapter before FWRouter can change nodes inside that external system. Without that adapter, a confirmed traffic stall is logged as `WATCHDOG_EXTERNAL_FAILOVER_UNAVAILABLE` instead of trying to switch Mihomo.

For `replacement_target=xray`, the contract exposes an `explicit_client_runtime` block. It describes expected optional endpoints such as `client_inventory_url`, `subscription_base_url`, `traffic_stats_url` and `reload_url`. These fields let a developer wire a compatible external client core consciously; FWRouter still needs adapter code before it can replace every built-in Xray management route automatically.

Example UI endpoints line:

```text
tcp_redir_port=16080, udp_tproxy_port=16081, full_tcp_redir_port=16082, full_udp_tproxy_port=16083, healthcheck_url=http://127.0.0.1:9090/health
```

Expected healthcheck response:

```json
{
  "status": "ok",
  "runtime_type": "sing-box",
  "selected_node": "auto",
  "version": "1.x"
}
```

## External Network Source

Use this for systems that should describe clients or networks to FWRouter.

Supported registration fields:

```text
client_inventory_url=http://127.0.0.1:8080/clients, interface_name=wg0, client_cidr=100.64.0.0/10, healthcheck_url=http://127.0.0.1:8080/health
```

Suggested inventory response:

```json
{
  "status": "ok",
  "clients": [
    {
      "id": "stable-client-id",
      "label": "Laptop",
      "address": "100.64.1.20",
      "metadata": {}
    }
  ]
}
```

This registers the source and shows the contract in UI. Making a new source produce real FWRouter subjects still requires backend provider wiring.
