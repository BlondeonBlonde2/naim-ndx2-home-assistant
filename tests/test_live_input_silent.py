"""NDX2: a live input that reports "playing" without audio must not show PLAYING.

On a live input (S/PDIF, optical, ...) the NDX2's GET /nowplaying reports
transportState 2 (playing) even when nothing upstream is sending audio; only
`audioPresent` = "0" tells the two apart. The push socket keeps sending
`state: playing` plus a moving `playTime` about 3-4 times a second, and has no
audioPresent field at all, so the poll must decide and the pushes must defer.

Fixtures (tests/fixtures/ndx2), captured 2026-12-12 from a Naim NDX2 on Digital 1
with no source playing: GET /nowplaying, GET /inputs, and 10 s of the :4545 push
socket (36 messages; the device member id replaced with zeros).
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.media_player import MediaPlayerState

from custom_components.naim_media_player.client import NaimClient
from custom_components.naim_media_player.state import NaimPlayerState

FIXTURES = Path(__file__).parent / "fixtures" / "ndx2"

# A push from a non-live source (synthetic; no capture of one exists yet).
OTHER_SOURCE_PUSH = json.dumps(
    {
        "data": {
            "state": "playing",
            "trackRoles": {
                "path": "spotify:track:0",
                "title": "Some Track",
                "mediaData": {"metaData": {"live": False}},
            },
        },
        "playTime": {"i64_": 5000},
    }
)


def _nowplaying() -> dict:
    return json.loads((FIXTURES / "nowplaying_dig1_silent.json").read_text())


def _push_messages() -> list[str]:
    raw = (FIXTURES / "ws_dig1_silent.raw").read_text()
    decoder = json.JSONDecoder()
    messages, i = [], 0
    while True:
        while i < len(raw) and (raw[i].isspace() or raw[i] == "\x00"):
            i += 1
        if i >= len(raw):
            return messages
        obj, i = decoder.raw_decode(raw, i)
        messages.append(json.dumps(obj))


@pytest.fixture
def changes() -> list[int]:
    return []


@pytest.fixture
def state(changes) -> NaimPlayerState:
    return NaimPlayerState(on_change=lambda: changes.append(1))


def _client(hass, state, nowplaying: dict) -> tuple[NaimClient, dict]:
    """A client whose HTTP reads return `payloads` (no network, no aioresponses)."""
    client = NaimClient(hass, "192.0.2.10", 15081, 4545, state)
    payloads = {"power": {"system": "on"}, "nowplaying": nowplaying}

    async def fake_get(endpoint, single_attempt=False):
        return payloads.get(endpoint)

    client._get_json_safe = AsyncMock(side_effect=fake_get)
    return client, payloads


def test_fixtures_are_the_silent_live_case():
    np = _nowplaying()
    assert (np["transportState"], np["live"], np["audioPresent"], np["source"]) == ("2", "1", "0", "inputs/dig1")
    messages = _push_messages()
    assert len(messages) == 36
    assert all("audioPresent" not in m for m in messages)
    assert all(json.loads(m)["data"]["state"] == "playing" for m in messages)


async def test_poll_silent_live_input_is_idle_not_playing(hass, state):
    client, _ = _client(hass, state, _nowplaying())
    await client.poll_state()

    assert state.playing_state == MediaPlayerState.IDLE
    assert state.state == MediaPlayerState.ON
    assert state.media_info.position is None
    assert state.source == "inputs/dig1"


async def test_pushes_on_silent_live_input_write_nothing(hass, state, changes):
    client, _ = _client(hass, state, _nowplaying())
    await client.poll_state()
    messages = _push_messages()
    await client._handle_message(messages[0])  # may set title / duration once
    before = len(changes)

    for message in messages[1:]:
        await client._handle_message(message)

    assert len(changes) == before  # 35 pushes, 0 state writes
    assert state.state == MediaPlayerState.ON
    assert state.media_info.position is None


async def test_audio_present_restores_playing_and_pushed_position(hass, state):
    client, payloads = _client(hass, state, _nowplaying())
    await client.poll_state()
    payloads["nowplaying"] = {**_nowplaying(), "audioPresent": "1"}
    await client.poll_state()
    assert state.playing_state == MediaPlayerState.PLAYING

    message = _push_messages()[0]
    await client._handle_message(message)
    assert state.media_info.position == pytest.approx(json.loads(message)["playTime"]["i64_"] / 1000)


async def test_push_from_another_source_clears_the_silent_flag(hass, state):
    client, _ = _client(hass, state, _nowplaying())
    await client.poll_state()
    await client._handle_message(_push_messages()[0])

    await client._handle_message(OTHER_SOURCE_PUSH)

    assert state.playing_state == MediaPlayerState.PLAYING
    assert state.media_info.position == 5.0


async def test_non_live_push_clears_the_flag_before_any_live_push(hass, state):
    client, _ = _client(hass, state, _nowplaying())
    await client.poll_state()

    await client._handle_message(OTHER_SOURCE_PUSH)

    assert state.playing_state == MediaPlayerState.PLAYING


async def test_poll_on_another_source_clears_the_silent_flag(hass, state):
    client, payloads = _client(hass, state, _nowplaying())
    await client.poll_state()
    payloads["nowplaying"] = {**_nowplaying(), "source": "inputs/spotify", "live": "0", "audioPresent": "1"}
    await client.poll_state()

    await client._handle_message(OTHER_SOURCE_PUSH)
    assert state.playing_state == MediaPlayerState.PLAYING
    assert state.media_info.position == 5.0
