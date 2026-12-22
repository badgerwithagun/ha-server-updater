"""Minimal Docker Registry HTTP API v2 client for update detection.

Only handles anonymous/public access, which covers Docker Hub images
(e.g. official ones like Caddy) and public GitHub Container Registry (GHCR)
packages, which is what images built by a plain GitHub Actions workflow end
up as. Anything requiring authentication, or any reference this module
can't confidently parse, is treated as "can't auto-detect" rather than
guessed at.
"""
from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

DOCKER_HUB_REGISTRY = "docker.io"
DOCKER_HUB_API_HOST = "registry-1.docker.io"
DOCKER_HUB_AUTH_REALM = "https://auth.docker.io/token"
DOCKER_HUB_AUTH_SERVICE = "registry.docker.io"

MANIFEST_ACCEPT_HEADERS = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)

_WWW_AUTHENTICATE_RE = re.compile(
    r'Bearer\s+realm="(?P<realm>[^"]+)"(?:,\s*service="(?P<service>[^"]+)")?'
)


MAX_REDIRECTS = 5


class RegistryError(Exception):
    """Raised when a registry cannot be queried (auth required, network error, ...)."""


@dataclass
class ImageReference:
    """A parsed 'registry/repo:tag' style Docker image reference."""

    registry: str
    repository: str
    tag: str | None
    digest: str | None

    @property
    def is_pinned_by_digest(self) -> bool:
        """Return True if the reference is already pinned to an exact digest."""
        return self.digest is not None


def parse_image_reference(ref: str) -> ImageReference:
    """Parse a Docker image reference into registry/repository/tag parts."""
    remainder = ref
    digest: str | None = None
    if "@" in remainder:
        remainder, digest = remainder.split("@", 1)

    tag: str | None = None
    last_slash = remainder.rfind("/")
    last_colon = remainder.rfind(":")
    if last_colon > last_slash:
        remainder, tag = remainder[:last_colon], remainder[last_colon + 1 :]

    parts = remainder.split("/")
    first = parts[0]
    if len(parts) > 1 and ("." in first or ":" in first or first == "localhost"):
        registry = first
        repository = "/".join(parts[1:])
    else:
        registry = DOCKER_HUB_REGISTRY
        repository = remainder
        if "/" not in repository:
            repository = f"library/{repository}"

    if digest is None and tag is None:
        tag = "latest"

    return ImageReference(registry=registry, repository=repository, tag=tag, digest=digest)


@asynccontextmanager
async def _async_get(
    session: aiohttp.ClientSession,
    url: str,
    timeout: int,
    params: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> AsyncIterator[aiohttp.ClientResponse]:
    """GET a URL, following redirects only over HTTPS.

    URLs come from image references and registry responses. Without this, a
    registry could point Home Assistant at plain-HTTP (e.g. internal) URLs.
    """
    try:
        target = URL(url)
    except ValueError as err:
        raise RegistryError(f"Invalid URL {url}") from err
    headers = dict(headers or {})
    for _ in range(MAX_REDIRECTS + 1):
        if target.scheme != "https":
            raise RegistryError(f"Refusing non-HTTPS URL {target}")
        async with session.get(
            target,
            params=params,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
            allow_redirects=False,
        ) as resp:
            location = resp.headers.get("Location")
            if resp.status not in (301, 302, 303, 307, 308) or not location:
                yield resp
                return
        try:
            redirect = target.join(URL(location))
            same_origin = redirect.origin() == target.origin()
        except ValueError as err:
            raise RegistryError(f"Invalid redirect from {target}: {location}") from err
        if not same_origin:
            # The token is only meant for the registry that asked for it.
            headers = {k: v for k, v in headers.items() if k != "Authorization"}
        # The redirect's URL already contains the query it needs.
        target, params = redirect, None
    raise RegistryError(f"Too many redirects from {url}")


async def _async_get_bearer_token(
    session: aiohttp.ClientSession, realm: str, service: str | None, repository: str, timeout: int
) -> str:
    params = {"scope": f"repository:{repository}:pull"}
    if service:
        params["service"] = service
    async with _async_get(session, realm, timeout, params=params) as resp:
        if resp.status != 200:
            raise RegistryError(f"Token request to {realm} failed ({resp.status})")
        data = await resp.json()
    token = data.get("token") or data.get("access_token")
    if not token:
        raise RegistryError(f"No access token in the response from {realm}")
    return token


async def async_get_remote_digest(
    session: aiohttp.ClientSession, image: ImageReference, timeout: int = 15
) -> tuple[str, str, dict]:
    """Look up the manifest digest for an image's tag on its registry.

    Raises RegistryError if the registry can't be queried anonymously or
    the reference can't be resolved (private image, unknown host, ...).
    """
    if image.is_pinned_by_digest:
        raise RegistryError("Image is already pinned by digest")

    if image.registry == DOCKER_HUB_REGISTRY:
        api_host = DOCKER_HUB_API_HOST
        realm, service = DOCKER_HUB_AUTH_REALM, DOCKER_HUB_AUTH_SERVICE
    else:
        api_host = image.registry
        realm, service = await _async_discover_auth(session, api_host, timeout)

    token = None
    if realm:
        token = await _async_get_bearer_token(session, realm, service, image.repository, timeout)

    headers = {"Accept": MANIFEST_ACCEPT_HEADERS}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    manifest_url = f"https://{api_host}/v2/{image.repository}/manifests/{image.tag}"
    async with _async_get(session, manifest_url, timeout, headers=headers) as resp:
        if resp.status != 200:
            raise RegistryError(
                f"Manifest request for {image.repository}:{image.tag} failed "
                f"({resp.status})"
            )
        digest = resp.headers.get("Docker-Content-Digest")
        content_type = resp.headers.get("Content-Type", "")
        body = await resp.json()

    if digest is None:
        raise RegistryError("Registry did not send a Docker-Content-Digest header")

    return digest, content_type, body


async def _async_discover_auth(
    session: aiohttp.ClientSession, api_host: str, timeout: int
) -> tuple[str | None, str | None]:
    async with _async_get(session, f"https://{api_host}/v2/", timeout) as resp:
        if resp.status == 200:
            return None, None
        if resp.status != 401:
            raise RegistryError(f"Registry {api_host} not reachable ({resp.status})")
        challenge = resp.headers.get("WWW-Authenticate", "")

    match = _WWW_AUTHENTICATE_RE.search(challenge)
    if not match:
        raise RegistryError(f"Couldn't parse the auth challenge from {api_host}")
    return match.group("realm"), match.group("service")


async def async_check_for_update(
    session: aiohttp.ClientSession, image_ref: str, local_digest: str | None, timeout: int = 15
) -> tuple[bool, str] | None:
    """Check whether a newer image is available for the given reference.

    Returns (update_available, remote_digest), or None if this can't be
    determined automatically (private/unreachable registry, digest-pinned
    reference, ...).
    """
    image = parse_image_reference(image_ref)
    if image.is_pinned_by_digest:
        return None

    try:
        remote_digest, content_type, body = await async_get_remote_digest(session, image, timeout)
    except (RegistryError, aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("Couldn't check %s for updates: %s", image_ref, err)
        return None

    if local_digest is None:
        # No recorded provenance for the locally running image (e.g. built
        # directly on the server rather than pulled from a registry) - we
        # cannot tell whether it matches what's remote, so this isn't a
        # "definitely outdated" call, it's a "can't tell" one.
        return None

    if local_digest == remote_digest:
        return False, remote_digest

    # Multi-arch images: the digest docker stores locally is often the
    # platform-specific manifest digest, not the top-level manifest list
    # digest we just compared against. If the remote is a list/index,
    # check whether the local digest is one of its children before
    # concluding there is an update.
    if "manifest.list" in content_type or "image.index" in content_type:
        child_digests = {entry.get("digest") for entry in body.get("manifests", [])}
        if local_digest in child_digests:
            return False, remote_digest

    return True, remote_digest
