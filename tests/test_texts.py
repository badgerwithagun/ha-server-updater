"""Runtime texts: language selection and complete translation files."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.server_updater.const import DOMAIN

from .conftest import notifications, setup_server
from .fake_server import FakeServer

COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN


def _messages(file: str) -> dict[str, str]:
    texts = json.loads((COMPONENT / file).read_text(encoding="utf-8"))["exceptions"]
    return {key: value["message"] for key, value in texts.items()}


@pytest.mark.parametrize("file", ["strings.json", "translations/de.json"])
def test_translations_match_english(file) -> None:
    def fields(messages: dict[str, str]) -> dict[str, set[str]]:
        return {key: set(re.findall(r"\{(\w+)\}", text)) for key, text in messages.items()}

    assert fields(_messages(file)) == fields(_messages("translations/en.json"))


@pytest.mark.parametrize("file", ["strings.json", "translations/de.json", "translations/en.json"])
def test_no_apostrophe_next_to_placeholder(file) -> None:
    """The frontend's message format takes '{x}' literally and shows "{x}"."""
    assert not re.findall(r"'[{}]", (COMPONENT / file).read_text(encoding="utf-8"))


def test_every_text_exists() -> None:
    source = "\n".join(path.read_text(encoding="utf-8") for path in COMPONENT.glob("*.py"))
    used = set(
        re.findall(
            r'(?:raise Server\w+Error|return ServerUpdaterError)\(\s*"(\w+)"'
            r'|async_text\(\s*(?:self\.)?hass,\s*"(\w+)"'
            r'|translation_key="(\w+)",\s*translation_placeholders',
            source,
        )
    )
    keys = {key for match in used for key in match if key} - {"reboot_required"}
    assert len(keys) > 30
    assert keys <= set(_messages("translations/en.json"))


@pytest.mark.parametrize(
    ("language", "version", "header", "notification", "error"),
    [
        ("en-GB", "(+1 package)", "| Package |", "Package update for **srv** failed:", "failed: dpkg broken"),
        ("de", "(+1 Paket)", "| Paket |", "Paket-Update für **srv** fehlgeschlagen:", "fehlgeschlagen: dpkg broken"),
    ],
)
async def test_configured_language(
    hass, servers, language, version, header, notification, error
) -> None:
    hass.config.language = language
    fake = FakeServer()
    fake.add_upgrade("openssl")
    fake.failures["dist-upgrade"] = (100, "dpkg broken")
    entry, _ = await setup_server(hass, servers, fake=fake)

    state = hass.states.async_all("update")[0]
    assert state.attributes["latest_version"].endswith(version)
    entity = hass.data["entity_components"]["update"].get_entity(state.entity_id)
    assert header in await entity.async_release_notes()

    with pytest.raises(HomeAssistantError) as raised:
        await hass.services.async_call(
            "update", "install", {"entity_id": state.entity_id}, blocking=True
        )
    # Translated by the frontend, so it needs the key rather than a fixed text.
    assert raised.value.translation_domain == DOMAIN
    assert raised.value.translation_key == "command_failed"
    message = next(iter(notifications(hass).values()))["message"]
    assert message.startswith(notification)
    assert error in message
