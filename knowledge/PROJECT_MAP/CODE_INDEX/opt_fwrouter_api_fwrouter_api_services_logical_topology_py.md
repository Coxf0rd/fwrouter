# `/opt/fwrouter-api/fwrouter_api/services/logical_topology.py`

## Purpose

Owns normalized logical-server members, runtime-adapter effective-member observation,
member health evidence, logical health aggregation, and bounded probe selection.

## Runtime Impact

Read projection observes runtime effective member without selecting a member. Background
observation persists the mapped effective `member_id`; member probes update
health evidence and the persisted round-robin cursor.

## Guardrails

- The active runtime adapter owns member selection and failover commands.
- `member_id` is internal identity; presentation labels are derived separately.
- Stale evidence is neither fresh healthy nor fresh failed.
- A direct member probe does not select or switch the runtime member. Importing
  a native snapshot may update the stored effective member to the one observed.
- Manual member ping requires a declared capability and a callable method for
  native group state and for at least one native probe. It prefers member probe
  over group probe. If native probing is unavailable, the existing callable local
  delay operation remains the fallback. Without either path, the route returns
  `ok=false` with `RUNTIME_LOCAL_PROBE_UNAVAILABLE` in `data.member_ping.error_code`.
  This describes the current internal contract, not a new API version.
- Exact logical-server batch checks use the generic logical-group-probe-many capability when available, then import each returned snapshot sequentially through the canonical health persistence path; unsupported topology or capability falls back to single checks.
- Duplicate transition detection compares persisted raw status rather than
  TTL-derived `stale`. Safe event-time logical-server label/member position is
  presentation context only; health storage and freshness semantics are unchanged.
