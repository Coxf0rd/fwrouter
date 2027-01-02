# Adapter boundaries

Start with the [external connection contract](../../../knowledge/EXTERNAL_CONNECTIONS.md)
if a service can implement the API itself. Read the role and operations in
`data.contract` from preview or the saved contract endpoint.
No Python integration is required for a client using an existing interface.
A connection ID identifies a service. API credentials and authorization
are configured separately.

For a new protocol, transport or engine, add a module in the matching folder
and register it in that family's catalog. The catalogs ship with reviewed
source code. Core does not import plugins from writable data directories.
Core retains routing intent, credential binding, storage, privileged apply,
recovery and auditing. Provider names and UI labels do not select handlers.

## Adapter SDK v1

Use the [catalog](../services/adapter_catalog.py) in a trusted development process
to inspect the installed contracts. Run this example from `backend/` with the
backend dependencies installed.

```python
from fwrouter_api.services.adapter_catalog import discover_adapter_registry

catalog = discover_adapter_registry()
for item in catalog.discover():
    print(item.to_dict())
uri = catalog.select("protocol", "vless", version=1, requires=("parse_uri",))
assert uri.adapter_id == "vless"
```

Discovery takes a snapshot of metadata. It does not resolve an active instance,
start a service, read credentials or test connectivity. Refresh the snapshot
after registration changes. No adapter management CLI or public discovery
endpoint is implemented. CLI support is planned.

### Compatibility and dispatch

[registry.py](registry.py) and [metrics_contract.py](metrics_contract.py) are
standalone standard-library modules. A manifest is data with exactly five fields.
Use `AdapterManifest.from_dict` and `to_dict` to round-trip it. For example, the
independent metrics producer describes its read operations as follows.

```json
{"family":"metrics","adapter_id":"meter_v1","contract_version":1,
 "required":["monthly","snapshot"],"optional":[]}
```

The pair `(family, adapter_id)` must be unique. Identifiers and operations match
`[a-z0-9][a-z0-9_.-]{0,127}`. Required operations define the profile. Optional
operations list only additional hooks actually offered. Each name occurs once
across both lists. A consumer passes every operation it needs in `requires`.
Only integer version 1 is supported. There is no downgrade, numeric coercion
or implicit substitution. Versions of provider payloads, metrics schemas and
the management API are separate.

Catch `AdapterContractError` and branch on `.code`. An unsupported version
(`ADAPTER_VERSION_UNSUPPORTED`), unknown ID (`ADAPTER_NOT_REGISTERED`) or
missing operation (`ADAPTER_CAPABILITY_UNAVAILABLE`) stops selection. Duplicate
IDs (`ADAPTER_ID_DUPLICATE`) invalidate the candidate registry. Descriptor
validation uses `MetricsAdapterError.code`. Report fixed codes without raw
credentials, payloads or query strings.

| Family | Registration and authority |
| --- | --- |
| `protocol` | [ProtocolIntegration](protocols/base.py) provides a matcher, normalizer and validator. Register reviewed implementations in [protocols/catalog.py](protocols/catalog.py). Declare URI, Xray, INI or Mihomo hooks only when implemented. |
| `subscription` | [Subscription formats](subscriptions/catalog.py) bind a detector, reader and rank. The detector returns `(count, placeholder)` or `None`. Order decides detection. Rank selects among successfully parsed responses. |
| `rules.source` | [Rule sources](rule_sources/__init__.py) bind unique URL schemes to a fetcher and optional version and path probes. |
| `provider` | [Provider definitions](providers/__init__.py) bind a reviewed factory, protocol list and material parser. Only the enabled provider and source with the matching credential revision can use that binding. |
| `runtime.vpn_dataplane`, `runtime.explicit_client_runtime` | [Runtime registrations](runtimes/catalog.py) expose capabilities by role. Resolve the current owner again at execution. Keep the selected registration and connection identity with the result. Discard stale results after replacement. |
| `external.ingress`, `external.client`, `external.management`, `external.payload` | [External adapter catalog](external_services/catalog.py), [Tailscale contract](external_services/tailscale.py), [client contract](external_services/xray_client.py), [payload decoders](external_services/payloads.py) and [management contract](external_services/management.py) describe observation, runtime binding, bounded response decoding or client transport. Authentication, roles, jobs, CAS and audit remain API-owned. |
| `metrics` | [Source descriptors](metrics/) select snapshot and monthly reads. The configured connection owns the endpoint. Only the selected accounting owner supplies counters. |
| `metrics.sink` | [Sink registrations](metrics/sinks.py) bind a versioned `push` manifest to a sender. Call `send_to_metrics_sink` explicitly. Registering a reader or sink schedules no outbound requests. |

### Binding a runtime or external service

- In [runtimes/catalog.py](runtimes/catalog.py), declare the role and replacement
  targets. The settings form reads `runtime_replacement_targets` without
  resolving a live engine. Register a `controller_factory` and `SelectorEvidence`
  for a controllable selector. Supply configuration digest and incarnation
  callbacks for that engine. A fixed target requires its own readback and
  incarnation pair. The executing registration and selected connection must
  still match after a change of owner.
- Use the projection hooks in [protocols/](protocols/) to describe one endpoint
  for both engines. Projection support does not change the traffic path.
  The shipped explicit client runtime hands off to the VPN dataplane.
- Register a network provider in [external_services/catalog.py](external_services/catalog.py).
  If its pull response has a distinct JSON shape, add a `PayloadAdapter` in
  [external_services/payloads.py](external_services/payloads.py) and select it
  with `collector_config.payload_adapter`. The decoder only normalizes data.
  It cannot write the database, add subjects or grant an operation.
  Declare its interface prefix, source CIDR and observation identity. Set
  `router_dns` only for an ingress that needs a local DNS listener. Listener
  discovery follows interface addresses within that prefix and CIDR.
  This opt-in never adds an interface to LAN DHCP or LAN traffic capture.
- For explicit client bindings, supply a `ClientAdapter` with its contract,
  binding reader and materializer. Match subject type and implementation
  together. Unknown implementations must never run another provider's hooks.
- [Service roles](external_services/roles.py) describe supported operations
  and delivery for each connection. [Management](external_services/management.py)
  describes the existing API. Display-only entries have no collector.
  The accounting role requires a compatible metrics endpoint and a single
  enabled accounting owner. A label, transport or claimed capability cannot
  change a role or grant scopes.

### Independent producer and contract tests

Run the [example producer](../../tests/fixtures/independent_metrics.py) from
`backend/`. It generates a synthetic descriptor and two response bodies keyed
by path. It needs only the two SDK files above in their source layout. It opens
no sockets and uses no SQLite, runtime or backend state.

```sh
python -I -B -S tests/fixtures/independent_metrics.py
python -m pytest -q tests/test_runtime_adapters.py tests/test_protocol_adapters.py \
  tests/test_provider_configuration.py tests/test_external_collectors.py \
  tests/test_native_proof.py tests/test_api_client_registry.py \
  tests/test_secure_events_api.py tests/test_endpoint_authority_inventory.py \
  tests/test_ui_next_readonly.py
```

The example stays in the test tree. The backend wheel carries the SDK, catalog
and reviewed JSON descriptors. From the repository root, run
`python tests/gates/test_gate_contract.py -k independent_metrics_example` to
exercise the example with only its SDK files, and
`python tests/gates/test_gate_contract.py -k wheel_verifier` to check packaging.
The installer and native proof readers must agree on every shipped SDK file
and descriptor. A data-only manifest cannot install an executable adapter.

Run proprietary producers outside Core under their own identity. Exchange
only the documented data. Do not mount the Core database or pass management
credentials to the producer. Keep [management authorization](../../../docs/API_CLIENT_REGISTRY.md)
separate from capabilities. Client kinds grant no roles. Registry admissions
check scoped credentials (`events.read` or `ui.client-list.write`) and share
a default 120 requests per minute per stable client ID in the API process.
The [authority matrix](../../../knowledge/audits/stage6_1_package_g_2026-11-03/ENDPOINT_AUTHORITY_MATRIX.md)
defines route-specific access. UI-next is read-only. Display labels and
observations cannot authorize operations or establish native proof.

## Rule update adapters

rule_sources/ is the extension point for rule update transports and encodings.
RuleSource separates fetch, version probing and explicit path classification.
The current catalog includes HTTP line feeds, Git sources and bounded json+https
feeds. Add a new source module with a RuleSource, register it in
rule_sources/__init__.py, and add contract tests. rules_compile.py and
rules_jobs.py consume the catalog, keep last-good state on failures, and retain
owner/CAS fencing around fetch, compile, DNS and Mihomo publication. A source
adapter cannot write SQLite or change routing policy.

## Metrics descriptor and transport

To add a compatible metrics service, install a reviewed JSON descriptor under `metrics/` with a unique `source` and `runtime_type`, `schema_version: 1`, `monthly_format: "standard_monthly_v1"`, and local `monthly_path`/`snapshot_path`. Select its `runtime_type` on the external connection and set `collector_config.url` to the loopback HTTP origin. The monthly response's `source` must match the descriptor. Descriptors are versioned source and follow normal deployment; writable runtime directories are not loaded. Discovery admits at most 64 regular descriptors of 16 KiB each. Complex proprietary formats need an external HTTP adapter that produces the standard contract. FWRouter never imports third-party Python from user data directories or gives it Core SQLite access.

Monthly responses use UTC periods, nullable unobserved counters, stable subject IDs, coverage/epoch, fresh `sampled_at`, `snapshot_id`, and health independent of pagination. Follow `next_offset` until `page_complete`; later requests include the first `snapshot_id`. The reader rejects changed snapshots and bounds one read to 20 pages, 10,000 rows, 5 MiB and five seconds. Snapshot ingestion is separately bounded to 2 MiB and validated against FWRouter identities/counter bindings. Unavailable selected sources never silently activate native accounting.

For a new accounting owner, `collector_config.interval_seconds` defaults to `60` to fit the 75-second Watchdog freshness window. Check existing explicit intervals: the generic collector default (300 seconds) is too slow for that window. Watchdog uses the selected source's sample time, not the heartbeat or import time. A monthly read may return the same owner's last snapshot marked `stale` for up to 120 seconds after loading; it never becomes a Watchdog signal. The accounting owner continues polling when its UI card is hidden; display visibility is presentation state only.

Xray v26.2.6 [registers user counters at first dispatch](https://github.com/XTLS/Xray-core/blob/v26.2.6/app/dispatcher/default.go#L149-L169). [QueryStats](https://github.com/XTLS/Xray-core/blob/v26.2.6/app/stats/command/command.go#L83-L111) lists registered counters, not configured clients. For a stable container epoch and a successful query, an absent pair starts at zero only if both directions are explicitly enabled for the client's policy level. A one-sided pair, a restart during the read, or loss of both positive totals in the same epoch must not replace the accounting baseline.


## Extension decision tree

Use the smallest boundary that owns the behavior.

- Add protocols/ when the endpoint format or protocol needs parsing, validation, Mihomo projection or Xray projection.
- Add runtimes/ when a new engine owns lifecycle, readiness, health or runtime configuration.
- Add providers/ when a remote service owns discovery, credentials, locations or member operations.
- Add external_services/ when a network ingress or external control source is observed by FWRouter. The adapter declares identity, interface and source network. Core still owns subjects, routing intent and privileged apply.
- Add metrics/ when an accounting source serves the standard snapshot/monthly contract. Use metrics/sinks.py for versioned outbound JSON delivery to a configured loopback sink. Reading and sending are separate capabilities.
- Add rule_sources/ when a source downloads or parses rules. Source transport and rule compilation stay separate.
- Add a subscription adapter only when a new encoding needs its own parser. Do not introduce a universal subscription model.

Each new adapter must declare its contract version and capabilities, reject unsupported fields, avoid credentials in diagnostics, and include a focused contract test. Registration is the only Core-facing edit.
