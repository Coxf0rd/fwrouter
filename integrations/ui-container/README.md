# Optional static UI container

This standalone Compose project serves the already published FWRouter static
UI. It does not install or publish assets, enable itself by default, or proxy
API requests. Browser `/api/v2` calls must be routed by the separately owned
management proxy on the same origin; this container returns 404 for `/api/`.

## Configure and start

Use a trusted static web-server image supplied by the operator and pinned by
immutable digest. Use an already provisioned nginx image with a readable
`/etc/nginx` directory and the standard HTTP modules. The container runs as
UID and GID 101. Published directories must be searchable and files readable
by that identity. Substitute the reviewed repository and digest before use.

```sh
export FWROUTER_UI_IMAGE=registry.example/nginx
export FWROUTER_UI_SHA256='<verified 64-character hex digest>'
export FWROUTER_UI_PORT=8081
cd /path/to/fwrouter/integrations/ui-container
docker compose config
docker compose up -d
```

Compose publishes only on host loopback. An independently configured trusted
management proxy may serve this upstream while sending `/api/v2` to its own
approved backend upstream. Do not expose port 8081 directly to untrusted
networks.

The exact `/opt/fwrouter-ui` path is mounted read-only. The installer publishes
that path atomically through a symlink; Docker resolves a bind source when the
container is created. The running container therefore keeps the release it
resolved at creation, while a later container recreate resolves the currently
published release. After a successful UI publication, refresh explicitly:

```sh
docker compose up -d --force-recreate
```

The published root and `/ui-next/` are both served from the same immutable
release. The container has no backend mount, Docker socket, host networking,
backend privileges, or access to backend state. It has no automatic cutover
relationship with the legacy UI or installer.

## Stop and rollback

Stop and remove this optional service with the same Compose settings.

```sh
docker compose down
```

To roll back after a UI publication, first use the established installer
publication rollback procedure to restore the prior `/opt/fwrouter-ui` target,
then recreate this container so it pins that target. The legacy UI and host
management proxy remain separately owned. This project does not change their
routing, authorization, or default selection.
