"""Narrow bearer capability admission for the client-list presentation field.

This verifier is deliberately independent from control-plane maintenance
admission. It authorizes one presentation mutation only.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass
import re
from threading import Event
from typing import Iterator
from urllib.parse import urlsplit

from fastapi import Request

from fwrouter_api.services import api_client_registry as client_registry


MAX_AUTHORIZATION_BYTES = 96
_SCOPE = "ui.client-list.write"
LOCAL_AUTHORITY = "127.0.0.1:5000"


class PresentationAdmissionError(PermissionError):
    def __init__(self, code: str, status_code: int) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class _Grant:
    def __init__(self, identity: "PresentationIdentity | None" = None) -> None:
        self.active = Event()
        self.active.set()
        self.identity = identity

    def revoke(self) -> None:
        self.active.clear()


_GRANT: contextvars.ContextVar[_Grant | None] = contextvars.ContextVar(
    "fwrouter_presentation_client_list_grant", default=None,
)


@dataclass(frozen=True)
class PresentationIdentity:
    assurance: str
    principal: str
    client_id: str | None = None
    credential_id: str | None = None
    kind: str | None = None
    display_tag: str | None = None
    policy_revision: int | None = None


def _request_token(request: Request) -> str:
    headers = request.scope.get("headers", [])
    auth = [value for key, value in headers if key.lower() == b"authorization"]
    if len(auth) != 1 or len(auth[0]) > MAX_AUTHORIZATION_BYTES:
        raise PresentationAdmissionError("PRESENTATION_CREDENTIAL_REQUIRED", 401)
    try:
        value = auth[0].decode("ascii")
    except UnicodeDecodeError as exc:
        raise PresentationAdmissionError("PRESENTATION_CREDENTIAL_INVALID", 401) from exc
    match = re.fullmatch(r"Bearer ([0-9a-f]{64})", value)
    if match is None:
        raise PresentationAdmissionError("PRESENTATION_CREDENTIAL_INVALID", 401)
    return match.group(1)


def _verify_request(request: Request) -> PresentationIdentity:
    headers = [(key.lower(), value) for key, value in request.scope.get("headers", [])]
    origins = [value for key, value in headers if key == b"origin"]
    if len(origins) > 1:
        raise PresentationAdmissionError("PRESENTATION_ORIGIN_INVALID", 403)
    token = _request_token(request)
    try:
        identity_data = client_registry.authenticate(token)
    except client_registry.RegistryError as exc:
        if exc.code == "API_CLIENT_CREDENTIAL_INVALID":
            raise PresentationAdmissionError("PRESENTATION_CREDENTIAL_INVALID", 401) from exc
        raise PresentationAdmissionError("PRESENTATION_AUTH_CONFIG_UNAVAILABLE", 503) from exc
    if _SCOPE not in identity_data["scopes"]:
        raise PresentationAdmissionError("PRESENTATION_SCOPE_FORBIDDEN", 403)
    identity = PresentationIdentity(
        assurance="credential_bound", principal="api-client",
        client_id=identity_data["client_id"], credential_id=identity_data["credential_id"],
        kind=identity_data["kind"], display_tag=identity_data["display_tag"],
        policy_revision=identity_data["policy_revision"],
    )
    if identity.kind == "web_ui" and not origins:
        raise PresentationAdmissionError("PRESENTATION_ORIGIN_REQUIRED", 403)
    if identity.kind in {"cli", "integration"} and origins:
        raise PresentationAdmissionError("PRESENTATION_ORIGIN_INVALID", 403)
    if origins:
        try:
            origin = origins[0].decode("ascii")
        except UnicodeDecodeError as exc:
            raise PresentationAdmissionError("PRESENTATION_ORIGIN_INVALID", 403) from exc
        canonical_origin = identity_data["canonical_origin"]
        if origin != canonical_origin:
            raise PresentationAdmissionError("PRESENTATION_ORIGIN_INVALID", 403)
        hosts = [value for key, value in headers if key == b"host"]
        expected_host = urlsplit(canonical_origin).netloc.encode("ascii")
        if len(hosts) != 1 or hosts[0] != expected_host:
            raise PresentationAdmissionError("PRESENTATION_ORIGIN_INVALID", 403)
    else:
        hosts = [value for key, value in headers if key == b"host"]
        peer = request.scope.get("client")
        if (len(hosts) != 1 or hosts[0] != LOCAL_AUTHORITY.encode("ascii")
                or not isinstance(peer, (tuple, list)) or not peer or peer[0] != "127.0.0.1"):
            raise PresentationAdmissionError("PRESENTATION_ORIGIN_REQUIRED", 403)
    return identity


@contextmanager
def verified_presentation_write(request: Request) -> Iterator[None]:
    """Establish and revoke a request-scoped, single-purpose grant."""
    try:
        lease_fd = client_registry._lock(False)
    except (OSError, client_registry.RegistryError) as exc:
        raise PresentationAdmissionError("PRESENTATION_AUTH_CONFIG_UNAVAILABLE", 503) from exc
    try:
        identity = _verify_request(request)
        if identity.client_id is not None:
            try:
                client_registry.admit_client_request(identity.client_id)
            except client_registry.RegistryError as exc:
                status = 429 if exc.code == "API_CLIENT_RATE_LIMITED" else 503
                code = exc.code if status == 429 else "PRESENTATION_AUTH_CONFIG_UNAVAILABLE"
                raise PresentationAdmissionError(code, status) from exc
        grant = _Grant(identity)
        from fwrouter_api.services.api_client_attribution import (
            build_attribution_snapshot, current_api_request_id,
            reset_attribution_snapshot, set_attribution_snapshot,
        )
        from fwrouter_api.services.event_contract import current_event_context
        event_context = current_event_context()
        attribution_token = set_attribution_snapshot(build_attribution_snapshot(
            identity,
            api_request_id=current_api_request_id(),
            caller_request_id=event_context.get("request_id"),
        ))
        marker = _GRANT.set(grant)
        try:
            yield
        finally:
            grant.revoke()
            _GRANT.reset(marker)
            reset_attribution_snapshot(attribution_token)
    finally:
        client_registry._unlock(lease_fd)


def require_presentation_write_grant() -> None:
    grant = _GRANT.get()
    if grant is None or not grant.active.is_set():
        raise PresentationAdmissionError("PRESENTATION_WRITE_ADMISSION_REQUIRED", 403)


def presentation_identity() -> PresentationIdentity:
    """Return immutable verified identity only while its request grant is live."""
    grant = _GRANT.get()
    if grant is None or not grant.active.is_set():
        raise PresentationAdmissionError("PRESENTATION_WRITE_ADMISSION_REQUIRED", 403)
    if grant.identity is None:
        raise PresentationAdmissionError("PRESENTATION_WRITE_ADMISSION_REQUIRED", 403)
    return grant.identity
