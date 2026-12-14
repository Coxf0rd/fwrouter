# Install And Deploy

## Source Tree

The canonical git/source root is `/srv/fwrouter`.

Component layout:

- `backend/` -> `/opt/fwrouter-api`
- `ui/` -> `/opt/fwrouter-ui`
- `runtimes/mihomo/` -> `/opt/fwrouter-mihomo`
- `runtimes/xray/` -> `/opt/fwrouter-xray`
- `host/systemd/` -> `/etc/systemd/system`
- `host/libexec/fwrouter/` -> `/usr/local/libexec/fwrouter`
- `host/sbin/` -> `/usr/local/sbin`
- `integrations/homeassistant/packages/fwrouter_control.yaml` -> `/app/config/homeassistant/packages/fwrouter_control.yaml`
- `integrations/homeassistant/scripts/fwrouter_action.py` -> `/app/config/homeassistant/scripts/fwrouter_action.py`
- `host/sysctl.d/` -> `/etc/sysctl.d`
- `host/iproute2/` -> `/etc/iproute2`
- `installer/` -> source-level install and validation tooling

`/opt`, `/etc`, `/usr/local`, `/var/lib`, `/var/log`, and `/run` are deployment/runtime targets, not the primary git working tree.

For an existing installation, [choose a deployment mode](../installer/README.md#choose-a-deployment-mode).
The fresh install and legacy procedures below are not fallbacks for a blocked update.

## Fresh Git Install

On a new Debian/Ubuntu-like host, first create the source tree from Git:

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates
sudo mkdir -p /srv
sudo git clone https://github.com/Coxf0rd/fwrouter.git /srv/fwrouter
cd /srv/fwrouter
```

Prepare the host using the [fresh component installation](#fresh-component-installation) below.

## Legacy D1 configured source

For a separately authorized D1 setup on a prepared host, install the explicit
deploy component from the same checkout:

```bash
sudo /srv/fwrouter/installer/install.sh --deploy --component deploy
sudo /usr/local/sbin/fwrouter-deploy --configure-source /srv/fwrouter
sudo /usr/local/sbin/fwrouter-deploy --check
```

The command records the selected checkout path and full commit in a root-owned
local config. The checkout must be root-owned, self-contained (a standard Git
checkout rather than a linked worktree or alternate object store), clean
(including ignored files), and have no group/world-writable or linked entries.
It must already be present on the prepared host. Selection performs no fetch. Review
the reported commit, then run `sudo /usr/local/sbin/fwrouter-deploy` to apply
that source. It installs only backend/UI using the existing installer and
controlled lifecycle, publishes the existing two-file host pair when its
content or required mode differs, and leaves persistent timers pending by default. Use the
explicit `--allow-timer-catchup` option only when timer catch-up is intended.
`--check` performs no writes. This command does not install the OS, provision
the host, fetch source, or run automatically.

This public command treats a completed lifecycle checkpoint as normal state:
when backend, UI, host pair, API health, Gateway listener, and active Xray/Mihomo
units pass, `--check` reports `NOOP`, and a later selected source can start a new
owner-controlled update. If the selected source already matches but one of
those runtime checks fails, the command reports the unhealthy state and stops
without reinstalling. An earlier one-off rollout wrapper may intentionally
refuse to create another operation after its first checkpoint completes.

The updater stores one root-owned `deployment-identity.json` beside the existing
controlled-rollout checkpoint. It records requested Git source identity separately
from the last completed backend/UI/host content identity, plus the updater
component's own provenance. Missing metadata on an older installation reads as
`UNKNOWN`; `--check` only reads it and never creates or updates it. Ordinary local
Git provenance does not mean Stable qualification. D1 records native proof and
deployment acceptance as `NOT_VERIFIED`, because native proof is not integrated
into this updater lifecycle. A lifecycle operation with pending timers stays
pending and is not promoted to the last completed install.

The explicit updater-module transition requires the prepared host's existing
`/usr/bin/gh` and a root operator to pin and confirm the exact current Main commit,
successful Main workflow run/attempt, evidence artifact ID/digest, and installed
old updater SHA-256. It queries the fixed `Coxf0rd/fwrouter` GitHub API, downloads
the pinned artifact to bounded temporary storage, verifies its API digest, and
runs the exact-source `tests/gates/evidence_bundle.py verify --require-main`
verifier only after its full declared source inventory and the candidate updater,
lock/lifecycle helpers, and wrapper match the pinned Git blobs. It does not
install `gh` or access the network during `--check`. The wrapper must already
match the candidate byte-for-byte; this bootstrap replaces one Python module
atomically and rejects wrapper ABI changes. It leaves backend/UI/host installation
and application last-verified identity untouched. To bootstrap an older installed
updater that does not yet know this option, use the separately reviewed existing
installer command `install.sh --deploy --component deploy` from the qualified
source; that installer atomically replaces the module and preserves an identical
wrapper.

After the selected checkout is configured and independently checked against the
GitHub API, invoke the explicit transition with all reviewed pins:

```bash
sudo /usr/local/sbin/fwrouter-deploy --self-upgrade \
  --main-sha '<40-character Main SHA>' --confirm-main-sha '<same Main SHA>' \
  --run-id '<successful Main run ID>' --run-attempt '<run attempt>' \
  --artifact-id '<Main evidence artifact ID>' --artifact-digest 'sha256:<API digest>' \
  --expected-installed-module-sha256 '<current updater module SHA-256>'
```

An interrupted updater transition can resume offline only with the exact same
source path/SHA, run/attempt, artifact ID/digest, old module hash, candidate hash,
and wrapper hash recorded in its root-owned pending identity. It cannot be rebased
onto a newer Main or different pins. `--check` reports that transition as pending;
normal application deployment refuses to overwrite it.

## Fresh component installation

Install the core control plane plus UI from the reviewed checkout, without bundled Mihomo/Xray runtimes:

```bash
sudo /srv/fwrouter/installer/install.sh --component backend --component host --component ui
```

Install managed runtime wrappers only when this host should run FWRouter-managed Mihomo or Xray:

```bash
sudo /srv/fwrouter/installer/install.sh --component mihomo
sudo /srv/fwrouter/installer/install.sh --component xray
```

Host-local secrets and runtime state are not cloned from Git. Configure `/opt/fwrouter-api/.env` from `backend/.env.example` after installing if local settings are needed. The installer restricts `.env` to mode `0600`; it contains ordinary deployment configuration, not credentials. Keep credentials in their dedicated secret inputs or persistent control-plane intent, and exclude them from user display settings and exports.

## Changing LAN/IP/Interface Layout

FWRouter should not be tied to `192.168.0.0/16` or a specific Ethernet interface name. Deployment-specific values live in one place: `/opt/fwrouter-api/.env`.

Typical block to change when moving to another LAN CIDR or physical interface names:

```env
FWROUTER_PROTECTED_IPV4_NETWORKS=["127.0.0.0/8","10.0.0.0/8","172.16.0.0/12","192.168.1.0/24","100.64.0.0/10","169.254.0.0/16","224.0.0.0/4"]
FWROUTER_TRUSTED_CLIENT_IPV4_NETWORKS=["192.168.1.0/24","100.64.0.0/10"]
FWROUTER_LAN_INTERFACE_ALLOWLIST=["eth0"]
FWROUTER_LAN_INTERFACE_DENY_PREFIXES=["docker","br-","veth","tailscale","virbr","lo"]
FWROUTER_LOCAL_LAN_HOSTS={"fwrouter.lan":"FWRouter UI via local ingress","homes.lan":"Home Assistant via local ingress"}
```

- `FWROUTER_PROTECTED_*`: direct-safe networks that must not enter proxy loops.
- `FWROUTER_TRUSTED_CLIENT_*`: client source networks allowed to reach FWRouter transparent ingress runtime ports.
- `FWROUTER_LAN_INTERFACE_ALLOWLIST`: explicit LAN interfaces when autodiscovery is too broad; leave `[]` for deny-prefix based autodiscovery.
- `FWROUTER_LOCAL_LAN_HOSTS`: local hostnames emitted by dnsmasq to the discovered router LAN IPv4.
- API binding is fixed at `127.0.0.1:5000` by the systemd unit; no `.env` key changes it.
- `FWROUTER_STATE_DIR` exists for isolated tests. `STATE_DIR` remains a temporary compatibility alias for test/local overrides; neither is a production install setting. The former JSON `FWROUTER_PATHS` example was not a working operator contract and is removed.
- CIDRs can be any valid deployment CIDR. Invalid/empty critical lists fall back to safe defaults.

Still change these outside FWRouter env when the host address changes:

- Linux host static IP/addressing and DHCP range in system network/dnsmasq configs.
- Nginx Proxy Manager upstream targets, for example `fwrouter.lan -> <router-ip>:5500`.
- External router/switch/VLAN configuration.

After editing `/opt/fwrouter-api/.env`, restart backend and regenerate/apply dataplane with the current desired global mode.

```bash
systemctl restart fwrouter-api.service
curl -sS -X POST http://127.0.0.1:5000/api/v2/routing/global \
  -H 'Content-Type: application/json' \
  -d '{"mode":"selective","requested_by":"operator_network_layout_change","run_now":true}'
/usr/local/libexec/fwrouter/dataplane-check.sh \
  /var/lib/fwrouter-v2/generated/dataplane/current.nft \
  /var/lib/fwrouter-v2/generated/dataplane/current-manifest.json
```

## Main Installer

Use `/srv/fwrouter/installer/install.sh`.

The installer can deploy all components or one focused component:

```bash
/srv/fwrouter/installer/install.sh --all
/srv/fwrouter/installer/install.sh --component backend
/srv/fwrouter/installer/install.sh --component ui
/srv/fwrouter/installer/install.sh --component mihomo
/srv/fwrouter/installer/install.sh --component xray
/srv/fwrouter/installer/install.sh --component host
```

The optional `homeassistant` component deploys FWRouter's package and action script only. It is excluded from `--all` because Home Assistant is an external service:

```bash
/srv/fwrouter/installer/install.sh --deploy --component homeassistant
docker exec homeassistant python -m homeassistant --script check_config --config /config
```

Deploy does not reload or restart Home Assistant. After a successful configuration check, restart the container during the separately approved HA rollout. Keep this component out of routine FWRouter API/UI deploys.

At target `/`, the installer may also install component-scoped dependencies, prepare the backend venv, install systemd units/timers, install sysctl and policy-routing fragments, run backend bootstrap state setup, run `systemctl daemon-reload`, enable selected services/timers, and apply `sysctl --system`. Docker network creation is limited to selected managed runtime components (`mihomo` or `xray`) and uses `FWROUTER_DOCKER_PROXY_NETWORK`, defaulting to `fwrouter_proxy`.

For separately authorized manual code-only maintenance on a prepared host,
the installer has a deploy mode. It is not an alternative to a blocked Stable update:

```bash
/srv/fwrouter/installer/install.sh --deploy --component backend --component ui
```

Deploy mode copies selected local source components into their live targets and skips apt dependency installation, backend venv setup, systemd enable/daemon-reload, Docker network creation, and `sysctl --system`. Restart or reload the affected service explicitly after deploy when needed.

The installer must not copy `.env`, `.venv`, SQLite databases, generated runtime state, logs, caches, backup files, archives, `__pycache__`, `.pytest_cache`, or `*.pyc`.

## Source Contract

- Git stores the component source tree, not a live server dump.
- Secrets and runtime state remain host-local.
- Run `/srv/fwrouter/installer/check-clean-tree-surface.sh` before commit or deploy.
- Old live helpers under `/opt/fwrouter-api/scripts/` may still be present on the host, but source-level installation is owned by `/srv/fwrouter/installer/`.

## Bootstrap State

`/opt/fwrouter-api/scripts/bootstrap-state.sh` creates runtime directories:

- `/var/lib/fwrouter-v2/{cache,generated,jobs,state,last-good,rules,xray}`
- `/var/log/fwrouter/{operational,technical,xray}`
- `/run/fwrouter-v2`

## Manual Deployment Minimum

Fresh setup or separately approved legacy maintenance only. For a core-only host:

```bash
/srv/fwrouter/installer/install-host-dependencies.sh --yes --component backend --component host
/srv/fwrouter/installer/install.sh --component backend --component host
systemctl daemon-reload
systemctl enable fwrouter-api.service fwrouter-maintenance.timer fwrouter-jobs-retention-dry-run.timer fwrouter-traffic-collect.timer
systemctl restart fwrouter-api.service
```

Bundled managed Mihomo/Xray runtimes are installed separately:

```bash
/srv/fwrouter/installer/install.sh --component mihomo
/srv/fwrouter/installer/install.sh --component xray
systemctl daemon-reload
systemctl enable fwrouter-mihomo.service fwrouter-xray.service fwrouter-xray-sub-gateway.service fwrouter-subscription-refresh.timer
systemctl restart fwrouter-mihomo.service fwrouter-xray.service fwrouter-xray-sub-gateway.service
```

`install-host-dependencies.sh` targets Debian/Ubuntu-like hosts with `apt-get` and accepts `--component` plus `--dry-run`. Component package scopes are:

- `backend`: Python/venv/SQLite and minimal transfer/archive tools.
- `host`: `nftables`, `iproute2`, `iptables`, `conntrack`, `dnsmasq`, `dnsutils`, `procps`, and `kmod`.
- `mihomo`/`xray`: Docker/compose candidates when missing plus TUN support tooling.
- `ui`: no system runtime packages.

If `docker` and `docker compose` already exist, Docker packages are skipped so Docker CE/containerd.io hosts do not conflict with Debian `docker.io`. Non-apt distributions need a separate package mapping.

`conntrack` is optional for apply success. When present, apply can clear old client IPv4 flows after VPN/selective dataplane changes so new TCP connections pass through fresh transparent redirect/TProxy rules.

## Controlled JIT recovery owner

For an existing installation, use the separately approved controlled backend
procedure in [MANUAL_DEPLOYMENT_BACKEND_PREREQUISITE](../docs/MANUAL_DEPLOYMENT_BACKEND_PREREQUISITE.md).
The lifecycle's opt-in schema-4 Mihomo quiescence stops and releases only the
pinned existing container; it does not replace images or apply configuration.
This is needed when the writable runtime cache belongs to the protected backup.
The ordinary stop/resume contract and explicit timer catch-up decision remain.

The installed `xray generation proof-only-refresh` CLI is restricted to an
already verified generation and the exact released operation/checkpoint/source
transition. `services/rollout_native_evidence.py` delegates native verification
and evidence publication to the existing Xray generation owner. It is not an
inventory refresh, native repair, general recovery admission or deployment
approval. Full physical native proof remains mandatory. Private operation-bound
backup, policy and orchestrator artifacts stay outside the public repository.

## Safe Deployment Sequence

1. Review changes in the source checkout, run `/srv/fwrouter/installer/check-clean-tree-surface.sh` and commit the reviewed source. Development does not require a host deployment.
2. When a candidate is selected for qualification, use GitHub Actions, not the installed host. Match the run's actual commit SHA to the reviewed candidate. Full pre-PR qualification is not required for every commit.
3. Only for a separately authorized host change, [choose a deployment mode](../installer/README.md#choose-a-deployment-mode).
4. After deployment, verify acceptance and smoke-check runtime with boot/dataplane diagnostics.

### UI publication behavior

The UI component uses immutable releases below `/opt/.fwrouter-ui-releases` and an atomic Linux `renameat2(RENAME_EXCHANGE)` pointer switch at `/opt/fwrouter-ui`. It requires a matching installed backend manifest from the trusted local source. Live deployment checks root ownership; disposable `--target` deployment uses the invoking user's ownership. Candidate files must be readable by the static server, directories traversable, and every entry must pass ownership, symlink, mode, size, hash, and directory durability checks before publication. Unsupported exchange fails closed. The initial real UI tree and every later active release are preserved under content-addressed release names. A subsequent publisher safely completes archival if interruption occurred immediately after exchange. An explicit restore accepts only a locally supplied UI tree whose digest matches an existing verified release and whose source backend manifest matches the installed backend; it atomically switches the same pointer and keeps the current release. This never restores the backend and is not an automatic rollback. This is server-side pointer atomicity; browser caching and HTML/JavaScript fetched across separate requests do not become a single atomic session. See [installer README](../installer/README.md#atomic-ui-publication) for the operator form and limitations.
