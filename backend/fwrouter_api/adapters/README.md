# Adapter boundaries

`adapters/metrics/` contains source-installed JSON descriptors selecting standardized metrics protocols. Add a descriptor to register a runtime type; descriptors cannot select arbitrary code or URLs. `adapters/external_services/` contains stable contracts for external services. `adapters/` also holds executable boundary code such as allowlisted scripts and provider protocol interfaces.

The current categories have different contracts:

- Protocols: `protocols/` and `protocol_integration.py` (VLESS/Reality, Trojan, Hysteria2, Shadowsocks and WireGuard).
- Runtime control: existing `mihomo.py`, `xray*.py` and `services/runtime_adapters.py`; runtime artifacts remain in the repository's `runtimes/` directory. A protocol is distinct from the engine running it.
- Provider APIs: `provider_base.py`, `stealthsurf*.py` and `services/provider_adapters.py`.
- Subscription and rule sources: `subscription.py` and `rules_sources.py`.
- External services: `external_services/providers.py`, exposed through the compatible `services/external_provider_registry.py` facade. Connection roles are management, VPN module, network/client source and display-only; HTTP, push, file and allowlisted command are delivery modes, not additional adapter categories.
- Metrics: `metrics/` descriptors select the standardized traffic snapshot/monthly API consumed by the existing traffic service.

Existing runtime/provider/source files remain in their current paths; no empty category directories are reserved. Core dataplane authority and the allowlisted script runner are infrastructure boundaries, not user plugin execution points. This package does not claim completion of the broader Stage 8A SDK.

To add a compatible metrics service, install a reviewed JSON descriptor under `metrics/` with a unique `source` and `runtime_type`, `schema_version: 1`, `monthly_format: "standard_monthly_v1"`, and local `monthly_path`/`snapshot_path`. Select its `runtime_type` on the external connection and set `collector_config.url` to the loopback HTTP origin. The monthly response's `source` must match the descriptor. Descriptors are versioned source and follow normal deployment; writable runtime directories are not loaded. Discovery admits at most 64 regular descriptors of 16 KiB each. Complex proprietary formats need an external HTTP adapter that produces the standard contract. FWRouter never imports third-party Python from user data directories or gives it Core SQLite access.

Monthly responses use UTC periods, nullable unobserved counters, stable subject IDs, coverage/epoch, fresh `sampled_at`, `snapshot_id`, and health independent of pagination. Follow `next_offset` until `page_complete`; later requests include the first `snapshot_id`. The reader rejects changed snapshots and bounds one read to 20 pages, 10,000 rows, 5 MiB and five seconds. Snapshot ingestion is separately bounded to 2 MiB and validated against FWRouter identities/counter bindings. Unavailable selected sources never silently activate native accounting.

For a new accounting owner, `collector_config.interval_seconds` defaults to `60` to fit the 75-second Watchdog freshness window. Check existing explicit intervals: the generic collector default (300 seconds) is too slow for that window. Watchdog uses the selected source's sample time, not the heartbeat or import time. A monthly read may return the same owner's last snapshot marked `stale` for up to 120 seconds after loading; it never becomes a Watchdog signal. The accounting owner continues polling when its UI card is hidden; display visibility is presentation state only.

Xray v26.2.6 [registers user counters at first dispatch](https://github.com/XTLS/Xray-core/blob/v26.2.6/app/dispatcher/default.go#L149-L169). [QueryStats](https://github.com/XTLS/Xray-core/blob/v26.2.6/app/stats/command/command.go#L83-L111) lists registered counters, not configured clients. For a stable container epoch and a successful query, an absent pair starts at zero only if both directions are explicitly enabled for the client's policy level. A one-sided pair, a restart during the read, or loss of both positive totals in the same epoch must not replace the accounting baseline.
