"""Media player entity for Naim devices."""

import logging
from datetime import datetime, timedelta

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_IP_ADDRESS, CONF_NAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval

from .client import NaimClient
from .const import (
    CONF_POLL_ENDPOINTS,
    CONF_POLL_INTERVAL,
    CONF_PUSH_ENABLED,
    CONF_SERIAL,
    CONF_SOURCES,
    CONF_VOLUME_STEP,
    DEFAULT_HTTP_PORT,
    DEFAULT_MODEL,
    DEFAULT_NAME,
    DEFAULT_POLL_ENDPOINTS,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_PUSH_ENABLED,
    DEFAULT_VOLUME_STEP,
    DOMAIN,
    STARTUP_POLL_ENDPOINTS,
)
from .state import NaimPlayerState

_LOGGER = logging.getLogger(__name__)

# This entity does NOT use Home Assistant's SCAN_INTERVAL polling. It used to poll
# every 3 seconds, which held the device at ~60 HTTP requests/minute while playing
# and was implicated in Qobuz/Tidal Connect audio degradation — see
# ~/.kiro/homelab/steering/ndx2-streaming-polling-plan-2026-09-27.md.
#
# Polling is now driven by async_track_time_interval at a configurable interval
# (default 60s) so it can be retuned or switched off from the UI without a code
# change, and so an interval of 0 means "no scheduled polling at all" — something a
# module-level SCAN_INTERVAL cannot express.
#
# power_state still has no push channel: the WebSocket streams nowplaying heartbeats
# continuously even while the device is in standby, so polling /power remains the
# only way to detect an externally-triggered power-on (e.g. via Spotify Connect).
# The `state` property below covers the gap between such an event and the next poll.


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities,
) -> None:
    """Set up the Naim Media Player from a config entry."""
    ip_address = entry.data[CONF_IP_ADDRESS]
    name = entry.data.get(CONF_NAME, DEFAULT_NAME)
    entity_id = entry.data.get("entity_id")

    def _option(key: str, default):
        """Read an option, preferring options over data, then the default.

        Existing entries predate these keys and carry `options: {}`, so a bare
        `entry.options.get(key)` would yield None rather than the default.
        """
        return entry.options.get(key, entry.data.get(key, default))

    volume_step = _option(CONF_VOLUME_STEP, DEFAULT_VOLUME_STEP)
    sources = entry.options.get(CONF_SOURCES) or entry.data.get(CONF_SOURCES)
    serial = entry.data.get(CONF_SERIAL)
    poll_interval = _option(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
    poll_endpoints = _option(CONF_POLL_ENDPOINTS, DEFAULT_POLL_ENDPOINTS)
    push_enabled = _option(CONF_PUSH_ENABLED, DEFAULT_PUSH_ENABLED)

    async_add_entities(
        [
            NaimPlayer(
                hass,
                name,
                ip_address,
                entity_id,
                volume_step,
                sources,
                serial,
                entry.unique_id,
                poll_interval=poll_interval,
                poll_endpoints=poll_endpoints,
                push_enabled=push_enabled,
            )
        ],
        True,
    )


class NaimPlayer(MediaPlayerEntity):
    """Thin Home Assistant entity adapter for Naim devices."""

    # Polling is driven by async_track_time_interval in async_added_to_hass rather
    # than Home Assistant's scan-interval loop, so the cadence is configurable and
    # can be switched off entirely — see the module comment above.
    _attr_should_poll = False

    _attr_supported_features = (
        MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.VOLUME_SET
        | MediaPlayerEntityFeature.VOLUME_MUTE
        | MediaPlayerEntityFeature.TURN_ON
        | MediaPlayerEntityFeature.TURN_OFF
        | MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.SELECT_SOURCE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SEEK
    )

    # NDX2 defaults (fork, 2026-12-12): the selectable inputs (`selectable` == "1") an NDX2 reports on
    # GET :15081/inputs, keyed by the device name - the same rule async_get_available_inputs() applies.
    # Only used when the config entry carries no sources.
    DEFAULT_SOURCE_MAP = {
        "Digital 1": "dig1",
        "Digital 2": "dig2",
        "Digital 3": "dig3",
        "Digital 4": "dig4",
        "Internet Radio": "radio",
        "Bluetooth": "bluetooth",
        "Spotify": "spotify",
        "Playqueue": "playqueue",
    }

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        ip_address: str,
        entity_id: str | None = None,
        volume_step: float = DEFAULT_VOLUME_STEP,
        sources: dict[str, str] | None = None,
        serial: str | None = None,
        unique_id: str | None = None,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        poll_endpoints: list[str] | None = None,
        push_enabled: bool = DEFAULT_PUSH_ENABLED,
    ) -> None:
        """Initialize the media player.

        `unique_id` should be the config entry's unique_id (computed once by
        config_flow.py from `serial or ip_address`), so the entity never
        derives a different identity than the config entry. If omitted (e.g.
        direct instantiation), it falls back to the same `serial or
        ip_address` rule to avoid a second, competing fallback string.
        """
        _LOGGER.info("Initializing Naim media player: %s at %s", name, ip_address)
        self._hass = hass
        self._attr_name = name
        self._ip_address = ip_address
        self._volume_step = volume_step / 100
        self._poll_interval = max(0, int(poll_interval))
        self._push_enabled = bool(push_enabled)
        self._poll_unsub: CALLBACK_TYPE | None = None

        if entity_id:
            self.entity_id = f"media_player.{entity_id}"
        # Otherwise leave entity_id unset so Home Assistant derives it from the name.

        self._attr_unique_id = unique_id or serial or ip_address
        self._attr_device_info = (
            DeviceInfo(
                identifiers={(DOMAIN, serial)},
                manufacturer="Naim",
                model=DEFAULT_MODEL,
                name=name,
            )
            if serial
            else None
        )
        self._source_map = sources if sources else self.DEFAULT_SOURCE_MAP.copy()
        self._source_list = list(self._source_map.keys())
        self._input_names = {input_id: name for name, input_id in self._source_map.items()}
        recurring = list(poll_endpoints if poll_endpoints is not None else DEFAULT_POLL_ENDPOINTS)
        # Startup reads the recurring set plus the one-shot extras, so a value that is
        # constant by design is learned once instead of polled forever.
        self._startup_poll_endpoints = frozenset(recurring) | frozenset(STARTUP_POLL_ENDPOINTS)
        self._state = NaimPlayerState(
            on_change=self._write_state_when_registered,
            debounce_timeout=2.0,
        )
        self._client = NaimClient(
            hass=hass,
            host=ip_address,
            http_port=DEFAULT_HTTP_PORT,
            ws_port=DEFAULT_PORT,
            state=self._state,
            poll_endpoints=recurring,
        )
        _LOGGER.debug(
            "Naim %s: poll_interval=%ss recurring=%s startup=%s push=%s",
            name,
            self._poll_interval,
            sorted(recurring),
            sorted(self._startup_poll_endpoints),
            self._push_enabled,
        )

    def _write_state_when_registered(self) -> None:
        """Write HA state, skipping updates that arrive before HA registers the entity.

        The first poll runs during update_before_add, when entity_id is not yet
        assigned; writing then raises and aborts the entity add.
        """
        if self.hass is None or self.entity_id is None:
            return
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Start the push channel and the poll timer, as configured."""
        if self._push_enabled:
            await self._client.start_websocket()
        else:
            _LOGGER.debug("Naim %s: push socket disabled by configuration", self._attr_name)

        if self._poll_interval > 0:
            self._poll_unsub = async_track_time_interval(
                self.hass,
                self._async_scheduled_poll,
                timedelta(seconds=self._poll_interval),
            )
        else:
            _LOGGER.debug(
                "Naim %s: scheduled HTTP polling disabled (interval 0)", self._attr_name
            )

    async def _async_scheduled_poll(self, _now) -> None:
        """Poll the device on the configured interval."""
        await self._client.poll_state()

    @property
    def available(self) -> bool:
        """Return whether the device is available.

        Either channel proves the device is alive: a healthy poll or a live
        WebSocket. A transient drop of one channel must not flap the entity.
        """
        return bool(self._state.available or self._client.connected)

    @property
    def state(self) -> MediaPlayerState | None:
        """Return the current state, preferring a live pushed transport state.

        `power_state` has no push channel, so under a slow poll it can be up to one
        interval stale — and it is initialised to OFF. A stream started outside Home
        Assistant (Qobuz/Tidal Connect from the phone, which is the normal case here)
        would therefore read OFF, greying out the dashboard's transport controls while
        music is audibly playing.

        A push channel that is *currently connected* and reporting playing/paused is
        proof the device is on, so it wins. The `connected` guard is what keeps this
        honest: a last-known "playing" can never outlive the socket that reported it,
        so a device powered off behind our back falls back to `power_state` as soon as
        the socket drops rather than being reported as playing forever.
        """
        state = self._state.state
        if state == MediaPlayerState.OFF and self._client.connected:
            pushed = self._state.playing_state
            if pushed in (MediaPlayerState.PLAYING, MediaPlayerState.PAUSED):
                return pushed
        return state

    @property
    def volume_level(self) -> float:
        """Return the volume level."""
        return self._state.volume

    @property
    def is_volume_muted(self) -> bool:
        """Return whether volume is muted."""
        return self._state.muted

    @property
    def source(self) -> str | None:
        """Return the configured name for the device's current input.

        The device reports its input as a path ("inputs/hdmi"); Home Assistant
        expects a member of `source_list`, so an input outside the configured
        map has no name to report.
        """
        raw = self._state.source
        if not raw:
            return None
        return self._input_names.get(raw.removeprefix("inputs/"))

    @property
    def source_list(self) -> list[str]:
        """Return available sources."""
        return self._source_list

    @property
    def media_title(self) -> str | None:
        """Return media title."""
        return self._state.media_info.title

    @property
    def media_artist(self) -> str | None:
        """Return media artist."""
        return self._state.media_info.artist

    @property
    def media_album_name(self) -> str | None:
        """Return media album."""
        return self._state.media_info.album

    @property
    def media_duration(self) -> int | float | None:
        """Return media duration."""
        return self._state.media_info.duration

    @property
    def media_position(self) -> int | float | None:
        """Return media position."""
        return self._state.media_info.position

    @property
    def media_position_updated_at(self) -> datetime | None:
        """Return when the position was last updated, so HA can interpolate the progress bar."""
        return self._state.media_info.position_updated_at

    @property
    def media_image_url(self) -> str | None:
        """Return media image URL."""
        return self._state.media_info.image_url

    async def async_update(self) -> None:
        """Poll current device state.

        Called once by `update_before_add` and by any manual
        `homeassistant.update_entity`, so it reads the wider startup set — the
        recurring endpoints plus `/levels`, whose value is a constant on this install
        (fixed output into the SUPERNAIT 3) and is therefore not polled repeatedly.
        """
        await self._client.poll_state(self._startup_poll_endpoints)

    async def async_turn_on(self) -> None:
        """Turn on the device."""
        await self._client.set_power(True)

    async def async_turn_off(self) -> None:
        """Turn off the device."""
        await self._client.set_power(False)

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level."""
        volume = max(0.0, min(1.0, volume))
        await self._client.set_volume(int(round(volume * 100)))

    async def _async_step_volume(self, direction: int) -> None:
        """Change volume by one configured step in the given direction (+1/-1)."""
        current_percent = int(round(self._state.volume * 100))
        step_percent = int(round(self._volume_step * 100))
        target_percent = max(0, min(100, current_percent + direction * step_percent))
        await self._client.set_volume(target_percent)

    async def async_volume_up(self) -> None:
        """Increase volume by one configured step."""
        await self._async_step_volume(1)

    async def async_volume_down(self) -> None:
        """Decrease volume by one configured step."""
        await self._async_step_volume(-1)

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute volume."""
        await self._client.set_mute(bool(mute))

    async def async_media_play(self) -> None:
        """Play or resume media."""
        await self._client.send_playback_command("playpause")

    async def async_media_pause(self) -> None:
        """Pause media."""
        await self._client.send_playback_command("playpause")

    async def async_media_stop(self) -> None:
        """Stop media."""
        await self._client.send_playback_command("stop")

    async def async_media_next_track(self) -> None:
        """Skip to the next track."""
        await self._client.send_playback_command("next")

    async def async_media_previous_track(self) -> None:
        """Skip to the previous track."""
        await self._client.send_playback_command("prev")

    async def async_media_seek(self, position: float) -> None:
        """Seek to a position in the current track."""
        await self._client.seek(max(0, round(position * 1000)))

    async def async_select_source(self, source: str) -> None:
        """Select a source."""
        if source in self._source_map:
            await self._client.select_input(self._source_map[source])

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the poll timer and clean up the WebSocket connection."""
        if self._poll_unsub is not None:
            self._poll_unsub()
            self._poll_unsub = None
        await self._client.stop_websocket()
