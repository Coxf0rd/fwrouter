# Systemd

## Main Units

### `fwrouter-mihomo.service`

- type: `oneshot`, `RemainAfterExit=yes`
- ordering: `After/Wants=network-online.target docker.service`
- start: preflight requires TUN (`FWROUTER_REQUIRE_TUN=1`), then `docker compose up -d mihomo`. The unit waits only for a TCP connection to `127.0.0.1:5200`.
- backend-initiated Mihomo restart: `controller_ready` does not prove routing policy. After controller readiness, the backend restores selector state or verifies the requested generation.
- stop: `docker compose stop mihomo`
- risk: the unit itself does not restart automatically; container resilience comes from Docker `restart: unless-stopped`

### `fwrouter-xray.service`

- type: `oneshot`, `RemainAfterExit=yes`
- ordering: `After/Wants=network-online.target docker.service`
- start: `ExecStartPre` runs `docker network inspect "$FWROUTER_DOCKER_PROXY_NETWORK"`, then preflight requires TUN (`FWROUTER_REQUIRE_TUN=1`). The unit runs `docker compose up -d fwrouter-xray` without waiting for a port.
- backend: `RealXrayAdapter.health` checks config and Compose status, not traffic. `restore_last_good_config` requires a copy held in that adapter instance's memory, writes it back and requests a reload.
- risk: configured Docker network must exist before boot; default is `fwrouter_proxy`, legacy deployments can set `FWROUTER_DOCKER_PROXY_NETWORK=proxy_net`

### `fwrouter-api.service`

- type: `simple`
- ordering: `After/Wants=network-online.target`
- admission: `ExecCondition` runs `fwrouter_api_maintenance startup-check` and rejects startup early if admission is denied or the check fails.
- preflight: `fwrouter_api_maintenance run-api` rechecks admission under a shared lease before passing its file descriptor to `fwrouter-boot-preflight.sh`. By default, Core preflight does not require Docker, Mihomo, Xray, dnsmasq or TUN.
- start: a failed preflight prevents uvicorn from starting. On success, `run-api` preserves the lease descriptor across `exec` into `uvicorn fwrouter_api.main:app` for the API process lifetime.
- restart: `on-failure`
- runtime dir: `fwrouter-v2`
- hardening: `NoNewPrivileges=yes`, `ProtectSystem=full`, `ProtectHome=yes`, `PrivateTmp=yes`
- `UMask=0077` keeps SQLite state and newly generated private files inaccessible to unprivileged users.
- writable paths: `/var/lib/fwrouter-v2`, `/var/log/fwrouter`, `/run/fwrouter-v2`, `/etc/dnsmasq.d`, `/etc/iproute2/rt_tables.d`
- capability set: `CAP_NET_ADMIN CAP_NET_RAW`; this preserves nftables, policy routing, conntrack, and network probes while dropping broad root capabilities such as `CAP_SYS_ADMIN` and `CAP_SYS_MODULE`
- address families: `AF_UNIX AF_INET AF_INET6 AF_NETLINK` for SQLite/Docker/systemd sockets, API/probes, and netlink-backed routing/nftables operations
- Docker CLI calls from API runtime helpers use `/run/fwrouter-v2/docker-cli` as `DOCKER_CONFIG`/`HOME`, so `ProtectHome=yes` does not break Mihomo/Xray compose probes.
- kernel/host hardening: `ProtectClock=yes`, `ProtectKernelLogs=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `RestrictSUIDSGID=yes`, `LockPersonality=yes`, `RestrictRealtime=yes`, `SystemCallArchitectures=native`
- risk: backend can start as core control plane before optional runtimes; features that need a missing integration report degraded runtime status
- risk: do not add `PrivateNetwork`, `DynamicUser`, `ProtectKernelTunables`, strict syscall filters, or narrower read/write paths without retesting boot preflight, routing apply, dnsmasq config writes, Docker/runtime inventory, and recovery after restart

### `fwrouter-xray-sub-gateway.service`

- type: `simple`
- ordering: `After=network-online.target fwrouter-api.service docker.service`
- requires: `fwrouter-api.service`
- preflight: wait for `127.0.0.1:5000`
- restart: `always`
- risk: it is a follower service; API flaps cause gateway restarts

### `fwrouter-docker-subject-events.service`

- type: `simple`
- ordering: `After/Wants=docker.service fwrouter-api.service`
- start: `/usr/local/libexec/fwrouter/docker-subject-events.sh`
- restart: `always`
- risk: this is an inventory accelerator, not the source of truth; backend periodic scans must still work

### `dnsmasq.service` drop-in

- path: `/etc/systemd/system/dnsmasq.service.d/fwrouter-restart.conf`
- ownership: FWRouter-owned drop-in for the distribution `dnsmasq.service`
- restart: `on-failure`, `RestartSec=10s`
- risk: keeps LAN DNS/DHCP recovering after runtime nftset materialization failures without replacing the package unit

### `fwrouter-subscription-refresh.service`

- type: `oneshot`
- ordering: `After=network-online.target fwrouter-api.service docker.service`
- requires: `fwrouter-api.service`
- start: `/usr/local/sbin/fwrouter-subscription-refresh-job`
- timeout: `TimeoutStartSec=660`
- risk: creates backend jobs through API and polls until terminal status. The
  verified refresh can take several minutes because it includes runtime
  reconcile, convergence verification, and public snapshot promotion; the
  systemd timeout must stay above the wrapper wait so successful backend jobs
  do not appear as failed units.

### `fwrouter-subscription-refresh.timer`

- runs at 03:00, 07:00, 11:00, 15:00, 19:00, and 23:00 local time
- `Persistent=true`, `RandomizedDelaySec=5m`
- refreshes provider subscription inventory and runs the verified Mihomo/Xray pipeline; this is separate from client app polling hints

### `fwrouter-traffic-collect.service`

- type: `oneshot`
- ordering: `After/Wants=fwrouter-api.service`
- start: `/usr/local/libexec/fwrouter/traffic-collect-api.sh`
- risk: `JOB_CONFLICT` from an existing collect is a harmless skip

### `fwrouter-maintenance.service`

- type: `oneshot`
- start: `/opt/fwrouter-api/.venv/bin/python -m fwrouter_api_maintenance`
- risk: runs real maintenance, so cleanup must remain conservative
- default cleanup output is a compact one-line summary; schema-check/rebuild may emit expanded diagnostic output

### `fwrouter-jobs-retention-dry-run.service`

- type: `oneshot`
- ordering: `After=network-online.target fwrouter-api.service`
- requires: `fwrouter-api.service`
- start: `/usr/local/sbin/fwrouter-jobs-retention-dry-run`
- risk: diagnostic only; must not delete jobs or artifacts

## Timers

- `fwrouter-subscription-refresh.timer`
  runs every four hours at 03:00/07:00/11:00/15:00/19:00/23:00, with a five-minute randomized delay
- `fwrouter-maintenance.timer`
- `fwrouter-jobs-retention-dry-run.timer`
- `fwrouter-traffic-collect.timer`
  Runs every 60 seconds after `OnBootSec=2min` with `AccuracySec=1s`; this
  timer is part of the watchdog signal path, not just UI statistics.

## Deployment Rules

Changing unit files requires deploying the host component and running `systemctl daemon-reload`. Enable/disable semantics belong to installer operations, not ad-hoc edits in live `/etc`.
After `fwrouter-api.service` hardening changes, verify `systemd-analyze verify`, restart, `/api/v2/health`, `/api/v2/runtime`, selector state, routing re-apply of the current desired mode, `/usr/local/libexec/fwrouter/dataplane-check.sh`, and `/opt/fwrouter-api/scripts/check_boot_persistence.sh`.
