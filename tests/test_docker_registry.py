"""Registry requests: redirects are only followed over HTTPS."""
from __future__ import annotations

import pytest
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.server_updater.docker_registry import (
    RegistryError,
    async_check_for_update,
    async_get_remote_digest,
    parse_image_reference,
)

IMAGE = "registry.example/app:1"
PING = "https://registry.example/v2/"
MANIFEST = "https://registry.example/v2/app/manifests/1"
TOKEN = "https://auth.example/token"
DIGEST = {"Docker-Content-Digest": "sha256:new", "Content-Type": "application/json"}


def _challenge(realm: str) -> dict[str, str]:
    return {"WWW-Authenticate": f'Bearer realm="{realm}",service="registry.example"'}


async def _digest(hass) -> str:
    session = async_get_clientsession(hass)
    return (await async_get_remote_digest(session, parse_image_reference(IMAGE)))[0]


def _requested(aioclient_mock) -> list[str]:
    return [str(call[1]) for call in aioclient_mock.mock_calls]


async def test_https_redirect_is_followed_without_token(hass, aioclient_mock) -> None:
    aioclient_mock.get(PING, status=401, headers=_challenge(TOKEN))
    aioclient_mock.get(TOKEN, json={"token": "secret"})
    aioclient_mock.get(MANIFEST, status=307, headers={"Location": "https://cdn.example/m?sig=1"})
    aioclient_mock.get("https://cdn.example/m?sig=1", json={}, headers=DIGEST)

    assert await _digest(hass) == "sha256:new"
    registry, cdn = aioclient_mock.mock_calls[-2:]
    assert registry[3]["Authorization"] == "Bearer secret"
    assert "Authorization" not in cdn[3]


async def test_relative_redirect_keeps_token(hass, aioclient_mock) -> None:
    aioclient_mock.get(PING, status=401, headers=_challenge(TOKEN))
    aioclient_mock.get(TOKEN, json={"token": "secret"})
    aioclient_mock.get(MANIFEST, status=302, headers={"Location": "/moved"})
    aioclient_mock.get("https://registry.example/moved", json={}, headers=DIGEST)

    assert await _digest(hass) == "sha256:new"
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == "Bearer secret"


@pytest.mark.parametrize("step", ["ping", "realm", "token", "manifest"])
async def test_plain_http_is_never_requested(hass, aioclient_mock, step) -> None:
    internal = "http://192.168.1.1/admin"
    aioclient_mock.get(internal, json={"token": "x"}, headers=DIGEST)
    redirect = {"status": 302, "headers": {"Location": internal}}
    realm = internal if step == "realm" else TOKEN
    aioclient_mock.get(
        PING, **(redirect if step == "ping" else {"status": 401, "headers": _challenge(realm)})
    )
    aioclient_mock.get(TOKEN, **(redirect if step == "token" else {"json": {"token": "x"}}))
    aioclient_mock.get(MANIFEST, **(redirect if step == "manifest" else {"json": {}, "headers": DIGEST}))

    with pytest.raises(RegistryError, match="non-HTTPS"):
        await _digest(hass)
    assert not [url for url in _requested(aioclient_mock) if url.startswith("http://")]


@pytest.mark.parametrize("location", [PING, "https://registry.example:bad/"])
async def test_bad_redirects_mean_not_checkable(hass, aioclient_mock, location) -> None:
    aioclient_mock.get(PING, status=302, headers={"Location": location})
    session = async_get_clientsession(hass)
    assert await async_check_for_update(session, IMAGE, "sha256:old") is None
    assert len(aioclient_mock.mock_calls) <= 6
