"""Tests for authentication behavior."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from image_gen import __main__
from image_gen.app import create_app
from image_gen.auth import is_trusted_proxy
from image_gen.config import Settings
from image_gen.middleware import SocketPeerMiddleware
from image_gen.services.gemini import GeminiResult

VALID_PROMPT = (
    "A photorealistic image of a single red cube sitting on a clean white surface "
    "with soft studio lighting. The cube has slightly rounded edges and a matte finish. "
    "The background is a pure white gradient that fades gently, creating a minimal and "
    "elegant composition. Light reflects subtly off the surface beneath the cube, casting "
    "a soft shadow to the right. The overall aesthetic is clean, modern, and suitable for "
    "product photography or design reference material."
)


async def _make_auth_client(
    tmp_path: Path,
    mock_result: GeminiResult | None = None,
    trusted_proxies: tuple[str, ...] = ("127.0.0.1",),
    peer: str = "127.0.0.1",
):
    """Helper to create an app with auth enabled and proper lifespan."""
    settings = Settings(
        google_api_key="test-key",
        auth_enabled=True,
        trusted_proxies=list(trusted_proxies),
        data_dir=tmp_path / "data",
    )
    with patch("image_gen.services.gemini.genai.Client", return_value=MagicMock()):
        app = create_app(settings)
        async with LifespanManager(app):
            if mock_result:
                app.state.provider_registry["gemini"].generate_image = AsyncMock(
                    return_value=mock_result
                )
            transport = ASGITransport(app=SocketPeerMiddleware(app), client=(peer, 123))
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield client


async def test_auth_enabled_rejects_unauthenticated(tmp_path: Path) -> None:
    async for client in _make_auth_client(tmp_path):
        resp = await client.post(
            "/api/generate",
            json={"name": "test", "prompt": VALID_PROMPT},
        )
        assert resp.status_code == 401


async def test_auth_enabled_accepts_forward_auth_headers(
    tmp_path: Path, mock_gemini_result: GeminiResult
) -> None:
    async for client in _make_auth_client(tmp_path, mock_gemini_result):
        resp = await client.post(
            "/api/generate",
            json={"name": "auth-test", "prompt": VALID_PROMPT},
            headers={
                "Remote-User": "testuser",
                "Remote-Name": "Test User",
                "Remote-Email": "test@example.com",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["user_id"] == "testuser"


async def test_health_accessible_without_auth(tmp_path: Path) -> None:
    async for client in _make_auth_client(tmp_path):
        resp = await client.get("/health")
        assert resp.status_code == 200


@pytest.mark.parametrize(
    ("trusted_proxies", "peer"),
    [
        ((), "127.0.0.1"),  # the default trusts no one, loopback included
        (("172.20.0.5",), "172.20.0.6"),
        (("172.20.0.0/24",), "172.20.1.5"),
    ],
)
async def test_remote_user_from_untrusted_peer_is_rejected(
    tmp_path: Path, trusted_proxies: tuple[str, ...], peer: str
) -> None:
    async for client in _make_auth_client(tmp_path, trusted_proxies=trusted_proxies, peer=peer):
        resp = await client.get("/api/images", headers={"Remote-User": "admin"})
        assert resp.status_code == 401


async def test_remote_user_from_trusted_network_is_accepted(tmp_path: Path) -> None:
    async for client in _make_auth_client(
        tmp_path, trusted_proxies=("172.20.0.0/24",), peer="172.20.0.5"
    ):
        resp = await client.get("/api/images", headers={"Remote-User": "alice"})
        assert resp.status_code == 200


@pytest.mark.parametrize(
    ("peer", "expected"),
    [
        ("10.0.0.1", True),
        ("::ffff:10.0.0.1", True),
        ("fd00::1", True),
        ("::ffff:10.0.0.2", False),
        ("fd00::2", False),
        ("testclient", False),
        ("", False),
        (None, False),
    ],
)
def test_is_trusted_proxy(peer: str | None, expected: bool) -> None:
    settings = Settings(trusted_proxies=["10.0.0.1", "fd00::1"])
    assert is_trusted_proxy(peer, settings.trusted_proxies) is expected


def test_trusted_proxies_env_is_parsed_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMAGEGEN_TRUSTED_PROXIES", raising=False)
    assert Settings().trusted_proxies == []

    monkeypatch.setenv("IMAGEGEN_TRUSTED_PROXIES", '["10.0.0.1", "172.20.0.0/24"]')
    assert [str(n) for n in Settings().trusted_proxies] == ["10.0.0.1/32", "172.20.0.0/24"]

    monkeypatch.setenv("IMAGEGEN_TRUSTED_PROXIES", '["traefik"]')
    with pytest.raises(ValidationError):
        Settings()


@asynccontextmanager
async def _entrypoint_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer: str
) -> AsyncIterator[AsyncClient]:
    """Client for the app as uvicorn would build it from the entrypoint's arguments."""
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    monkeypatch.setenv("IMAGEGEN_GOOGLE_API_KEY", "test-key")
    monkeypatch.setenv("IMAGEGEN_AUTH_ENABLED", "true")
    monkeypatch.setenv("IMAGEGEN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IMAGEGEN_TRUSTED_PROXIES", '["172.20.0.5"]')
    with patch("image_gen.__main__.uvicorn.run") as run:
        __main__.main()

    config = uvicorn.Config(*run.call_args.args, **run.call_args.kwargs)
    config.load()
    with patch("image_gen.services.gemini.genai.Client", return_value=MagicMock()):
        async with LifespanManager(run.call_args.args[0]):
            transport = ASGITransport(app=config.loaded_app, client=(peer, 123))
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                yield client


async def test_entrypoint_ignores_forged_forwarded_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X-Forwarded-For must not let a direct client pose as the trusted proxy."""
    async with _entrypoint_client(tmp_path, monkeypatch, "203.0.113.9") as client:
        resp = await client.get(
            "/api/images", headers={"Remote-User": "admin", "X-Forwarded-For": "172.20.0.5"}
        )
    assert resp.status_code == 401


async def test_entrypoint_trusts_proxy_and_keeps_forwarded_scheme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A proxy's X-Forwarded-For must not hide it, and X-Forwarded-Proto still applies.

    The /mcp Origin guard needs the public scheme to recognize same-origin requests.
    """
    forwarded = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
    async with _entrypoint_client(tmp_path, monkeypatch, "172.20.0.5") as client:
        api = await client.get("/api/images", headers={"Remote-User": "alice", **forwarded})
        ui = await client.get("/ui", headers=forwarded)
    assert api.status_code == 200
    assert ui.headers["location"] == "https://test/ui/"


async def test_remote_user_is_rejected_when_socket_peer_was_not_recorded(tmp_path: Path) -> None:
    settings = Settings(
        google_api_key="test-key", trusted_proxies=["127.0.0.1"], data_dir=tmp_path / "data"
    )
    with patch("image_gen.services.gemini.genai.Client", return_value=MagicMock()):
        app = create_app(settings)
        async with (
            LifespanManager(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            resp = await client.get("/api/images", headers={"Remote-User": "alice"})
    assert resp.status_code == 401
