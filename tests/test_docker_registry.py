"""Requests to container registries: HTTPS only, also after redirects."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from custom_components.server_updater.docker_registry import async_check_for_update

DIGEST = "sha256:" + "a" * 64
IMAGE = "reg.example/app:1"
MANIFEST = "https://reg.example/v2/app/manifests/1"
CHALLENGE = {"WWW-Authenticate": 'Bearer realm="https://auth.example/token?x=1",service="reg"'}


class FakeSession:
    """Answers by URL without query; records requests."""

    def __init__(self, **changes) -> None:
        self.answers = {
            "https://reg.example/v2/": (401, CHALLENGE, None),
            "https://auth.example/token": (200, {}, {"token": "secret"}),
            MANIFEST: (200, {"Docker-Content-Digest": DIGEST}, {}),
        }
        self.requests: list = []

    def get(self, url, *, headers, allow_redirects):
        assert allow_redirects is False
        self.requests.append((url, headers.copy()))
        status, response_headers, body = self.answers[str(url.with_query(None))]

        class _Context:
            async def __aenter__(self):
                async def read():
                    return body if isinstance(body, bytes) else json.dumps(body).encode()

                return SimpleNamespace(status=status, headers=response_headers, read=read)

            async def __aexit__(self, *exc):
                return None

        return _Context()

    @property
    def urls(self) -> list[str]:
        return [str(url) for url, _ in self.requests]


async def test_token_and_digest() -> None:
    session = FakeSession()
    assert await async_check_for_update(session, IMAGE, DIGEST) == (False, DIGEST)
    assert await async_check_for_update(session, IMAGE, "sha256:old") == (True, DIGEST)
    # The realm's own query is kept.
    assert dict(session.requests[1][0].query) == {
        "x": "1", "scope": "repository:app:pull", "service": "reg",
    }
    assert session.requests[2][1]["Authorization"] == "Bearer secret"


async def test_redirect_to_other_host_without_token() -> None:
    session = FakeSession()
    session.answers["https://cdn.example/m"] = session.answers[MANIFEST]
    session.answers[MANIFEST] = (307, {"Location": "https://cdn.example/m?sig=2"}, b"")
    assert await async_check_for_update(session, IMAGE, DIGEST) == (False, DIGEST)
    url, headers = session.requests[-1]
    assert str(url) == "https://cdn.example/m?sig=2"
    assert "Authorization" not in headers and "Accept" in headers


async def test_redirect_on_same_host_keeps_token() -> None:
    session = FakeSession()
    session.answers["https://reg.example/other"] = session.answers[MANIFEST]
    session.answers[MANIFEST] = (302, {"Location": "/other"}, b"")
    assert await async_check_for_update(session, IMAGE, DIGEST) == (False, DIGEST)
    assert session.requests[-1][1]["Authorization"] == "Bearer secret"


@pytest.mark.parametrize("source", ["https://reg.example/v2/", "https://auth.example/token", MANIFEST])
@pytest.mark.parametrize("target", ["http://192.168.1.1/", "//", "file:///etc/passwd", "https://["])
async def test_redirect_only_to_https(source, target) -> None:
    session = FakeSession()
    session.answers[source] = (302, {"Location": target}, b"")
    assert await async_check_for_update(session, IMAGE, DIGEST) is None
    assert all(url.startswith("https://") for url in session.urls)
    assert "192.168" not in str(session.urls)


async def test_plain_http_realm() -> None:
    session = FakeSession()
    session.answers["https://reg.example/v2/"] = (
        401, {"WWW-Authenticate": 'Bearer realm="http://192.168.1.1/x"'}, b""
    )
    assert await async_check_for_update(session, IMAGE, DIGEST) is None
    assert len(session.requests) == 1


async def test_endless_redirect_and_broken_answer() -> None:
    session = FakeSession()
    session.answers[MANIFEST] = (302, {"Location": MANIFEST}, b"")
    assert await async_check_for_update(session, IMAGE, DIGEST) is None
    assert session.urls.count(MANIFEST) == 6

    session.answers[MANIFEST] = (200, {"Docker-Content-Digest": DIGEST}, b"<html>")
    assert await async_check_for_update(session, IMAGE, DIGEST) is None
