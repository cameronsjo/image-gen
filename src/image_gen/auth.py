"""Dual authentication: forward-auth headers (REST) + JWT (MCP).

REST endpoints rely on Traefik's Authelia forward-auth middleware — user identity
arrives via headers, which are believed only when the connecting address is listed in
IMAGEGEN_TRUSTED_PROXIES. MCP endpoints validate JWTs directly against the Authelia
OIDC issuer. Both paths resolve to an AuthenticatedUser.

Auth bypass is available via IMAGEGEN_AUTH_ENABLED=false for local development.
"""

from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address

import structlog
from fastapi import HTTPException, Request
from pydantic import IPvAnyNetwork

from image_gen.middleware import SOCKET_PEER_KEY

logger = structlog.get_logger()

# Headers set by Authelia forward-auth
HEADER_USER = "Remote-User"
HEADER_NAME = "Remote-Name"
HEADER_EMAIL = "Remote-Email"
HEADER_GROUPS = "Remote-Groups"


@dataclass(frozen=True)
class AuthenticatedUser:
    """Resolved user identity from either auth path."""

    user_id: str
    name: str
    email: str
    groups: list[str]


def _anonymous_user() -> AuthenticatedUser:
    """Default user when auth is disabled."""
    return AuthenticatedUser(
        user_id="anonymous",
        name="Anonymous",
        email="",
        groups=[],
    )


def is_trusted_proxy(peer: str | None, trusted: list[IPvAnyNetwork]) -> bool:
    """Whether *peer*, the connecting socket address, may assert a user identity."""
    try:
        address = ip_address(peer or "")
    except ValueError:  # no peer (e.g. a Unix socket) or not an IP address
        return False
    # A dual-stack listener reports IPv4 peers as ::ffff:a.b.c.d.
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in trusted)


async def get_current_user(request: Request) -> AuthenticatedUser:
    """Extract the authenticated user from the request.

    Returns the anonymous user when auth is disabled. Otherwise the forward-auth
    headers (set by Traefik/Authelia) are honored only from a trusted proxy.
    """
    settings = request.app.state.settings

    if not settings.auth_enabled:
        user = _anonymous_user()
        request.state.user_id = user.user_id
        return user

    # Try forward-auth headers (REST path behind Traefik)
    user_id = request.headers.get(HEADER_USER)
    peer = request.scope.get(SOCKET_PEER_KEY)
    if user_id and is_trusted_proxy(peer, settings.trusted_proxies):
        groups_raw = request.headers.get(HEADER_GROUPS, "")
        user = AuthenticatedUser(
            user_id=user_id,
            name=request.headers.get(HEADER_NAME, user_id),
            email=request.headers.get(HEADER_EMAIL, ""),
            groups=[g.strip() for g in groups_raw.split(",") if g.strip()],
        )
        request.state.user_id = user.user_id
        logger.debug("User authenticated via forward-auth", user_id=user.user_id)
        return user

    if user_id:
        logger.warning("Remote-User rejected: peer is not in IMAGEGEN_TRUSTED_PROXIES", peer=peer)
    else:
        logger.warning("No authentication credentials found")
    raise HTTPException(status_code=401, detail="Authentication required")
