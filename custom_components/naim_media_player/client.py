"""Device communication client for Naim Media Player."""

import asyncio
import contextlib
import json
import logging
import random
from collections.abc import Iterable
from typing import Any

import aiohttp
from homeassistant.components.media_player import MediaPlayerState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    DEFAULT_POLL_ENDPOINTS,
    POLL_LEVELS,
    POLL_NOWPLAYING,
    POLL_POWER,
)
from .exceptions import NaimConnectionError
from .state import NaimPlayerState, transport_int_to_ha_state, transport_string_to_ha_state

_LOGGER = logging.getLogger(__name__)

MAX_BUFFER_SIZE = 65536


def _is_silent_live(nowplaying: dict[str, Any]) -> bool:
    """True when /nowplaying describes a live input with no audio arriving.

    An NDX2 on a live input (S/PDIF, optical, ...) reports transportState 2
    (playing) whether or not anything upstream is sending audio; only
    `audioPresent` tells the two apart. The push socket has no such field.
    """
    return str(nowplaying.get("live")) == "1" and str(nowplaying.get("audioPresent")) == "0"


def _ms_to_seconds(value: Any) -> float | None:
    """Convert a device millisecond value (number or string) to seconds."""
    try:
        return float(value) / 1000
    except (TypeError, ValueError):
        return None


class NaimClient:
    """Consolidated HTTP API and WebSocket client for Naim devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        http_port: int,
        ws_port: int,
        state: NaimPlayerState,
        request_timeout: float = 10.0,
        max_retries: int = 3,
        ws_reconnect_interval: float = 5,
        poll_endpoints: Iterable[str] | None = None,
    ) -> None:
        """Initialize the client."""
        self._hass = hass
        self._host = host
        self._http_port = http_port
        self._ws_port = ws_port
        self._state = state
        self._session = async_get_clientsession(hass)
        self._request_timeout = request_timeout
        self._max_retries = max_retries
        self._ws_reconnect_interval = ws_reconnect_interval
        self._poll_endpoints = frozenset(
            poll_endpoints if poll_endpoints is not None else DEFAULT_POLL_ENDPOINTS
        )
        self._ws_task: asyncio.Task | None = None
        self._connected = False
        self._buffer = ""
        self._decoder = json.JSONDecoder()
        # Silent live input (see _is_silent_live). Set by the poll; while set, pushed
        # playing_state and position are dropped, because the device pushes
        # "playing" and a moving playTime ~3-4 times a second with no audio. Cleared
        # by a poll without the condition, or by a push from another source.
        self._silent_live = False
        self._silent_path: str | None = None
        self._last_push_path: str | None = None

    @property
    def connected(self) -> bool:
        """Return whether the WebSocket connection is currently live."""
        return self._connected

    async def set_value(self, endpoint: str, params: dict[str, str | int | bool]) -> None:
        """Set values through an API endpoint with retries."""
        await self._request("put", endpoint, params=params)

    async def send_command(self, endpoint: str, cmd: str, **params) -> None:
        """Send a command to the device with retries."""
        await self._request("get", endpoint, params={"cmd": cmd, **params})

    async def select_input(self, input_id: str) -> None:
        """Select an input source."""
        await self.send_command(f"inputs/{input_id}", "select")

    async def set_volume(self, volume: int) -> None:
        """Set device volume as an integer percentage."""
        volume = max(0, min(100, volume))
        await self.set_value("levels/room", {"volume": volume})
        await self._state.update(source="user", volume=volume / 100)

    async def set_mute(self, mute: bool) -> None:
        """Set device mute state."""
        await self.set_value("levels/room", {"mute": int(mute)})
        await self._state.update(source="user", muted=mute)

    async def set_power(self, on: bool) -> None:
        """Send a power command, reporting standby immediately but never power-on.

        The device applies standby at once, so writing OFF here is confirmed by the
        next poll. Waking is not symmetric: it can keep reporting standby for ~20s
        after being told to power on, so claiming ON published a state the next poll
        (3s) contradicted, and told anything waiting for the device that it was
        already up. Power is not a debounced field, so nothing protects such a claim.
        """
        await self.set_value("power", {"system": "on" if on else "lona"})
        if not on:
            await self._state.update(source="user", power_state=MediaPlayerState.OFF)

    async def send_playback_command(self, cmd: str) -> None:
        """Send a playback command."""
        await self.send_command("nowplaying", cmd)

    async def seek(self, position_ms: int) -> None:
        """Seek the current track. The device takes milliseconds."""
        await self.send_command("nowplaying", "seek", position=position_ms)

    async def poll_state(self, endpoints: Iterable[str] | None = None) -> None:
        """Fetch device state via HTTP for the given endpoints and write it to state.

        `endpoints` defaults to the configured recurring set; pass an explicit set for
        a one-off wider read (the entity does this once at startup to pick up
        `/levels`, which is a constant on this install and so is not polled).

        Uses a single-attempt request path so a poll never blocks
        async_update for the full retry/backoff duration on an
        unreachable device; nowplaying and levels/room are fetched
        concurrently to keep polling fast.

        Which endpoints are fetched is configurable because the device's control
        server shares its SoC with its audio pipeline — see the rationale in
        const.py. Every block below is guarded twice: a *disabled* endpoint is never
        written, and a *failed* endpoint is never written either. Both matter because
        the push socket also supplies the nowplaying fields, so writing None over
        them would clear live metadata rather than refresh it.
        """
        active = frozenset(endpoints) if endpoints is not None else self._poll_endpoints
        if not active:
            return

        want_power = POLL_POWER in active
        want_nowplaying = POLL_NOWPLAYING in active
        want_levels = POLL_LEVELS in active

        updates: dict[str, Any] = {}

        if want_power:
            power = await self._get_json_safe("power", single_attempt=True)
            if power is None:
                await self._state.update(source="poll", available=False)
                return

            await self._state.update(source="poll", available=True)

            if power.get("system") == "lona":
                await self._state.update(source="poll", power_state=MediaPlayerState.OFF)
                return

            # Reaching here means /power answered with something other than standby.
            updates["power_state"] = MediaPlayerState.ON

        if not (want_nowplaying or want_levels):
            if updates:
                await self._state.update(source="poll", **updates)
            return

        requested: list[tuple[str, str]] = []
        if want_nowplaying:
            requested.append((POLL_NOWPLAYING, "nowplaying"))
        if want_levels:
            requested.append((POLL_LEVELS, "levels/room"))

        responses = await asyncio.gather(
            *(self._get_json_safe(path, single_attempt=True) for _key, path in requested)
        )
        # Keep None (request failed) distinct from {} (answered, no such field).
        fetched: dict[str, dict[str, Any] | None] = {
            key: response for (key, _path), response in zip(requested, responses)
        }
        nowplaying = fetched.get(POLL_NOWPLAYING)
        levels = fetched.get(POLL_LEVELS)

        if not want_power:
            # With /power not polled, these fetches are the only liveness signal.
            if all(response is None for response in fetched.values()):
                await self._state.update(source="poll", available=False)
                return
            updates["available"] = True

        if nowplaying is not None:
            updates["playing_state"] = transport_int_to_ha_state(nowplaying.get("transportState"))
            updates["artist"] = nowplaying.get("artistName")
            updates["album"] = nowplaying.get("albumName")
            # The HTTP API reports these as millisecond strings and the WebSocket
            # reports the same values as millisecond numbers. Both channels must
            # write seconds, or each poll flips the value and the next WebSocket
            # message flips it back.
            updates["duration"] = _ms_to_seconds(nowplaying.get("duration"))
            updates["position"] = _ms_to_seconds(nowplaying.get("transportPosition"))
            updates["image_url"] = nowplaying.get("artwork")

            if _is_silent_live(nowplaying):
                if not self._silent_live:
                    _LOGGER.debug("Live input %s has no audio; reporting idle", nowplaying.get("source"))
                self._silent_live = True
                self._silent_path = self._last_push_path
                updates["playing_state"] = MediaPlayerState.IDLE
                updates["position"] = None
            else:
                self._silent_live = False

            # Passive inputs (Analogue, etc.) have no real track metadata, and the
            # device's nowplaying response intermittently omits "title" between polls
            # even while the source is unchanged — writing that through flickered the
            # displayed title on and off every ~3s. Only clear it when the source has
            # actually changed.
            title = nowplaying.get("title")
            raw_source = nowplaying.get("source")
            if title or (raw_source is not None and raw_source != self._state.source):
                updates["title"] = title

            # `source` is the device's canonical input path ("inputs/hdmi"); the entity
            # maps it to the configured name. The poll is its only writer — a second
            # writer guessing a name from the WebSocket payload made the two disagree.
            # This is why /nowplaying stays on the slow poll rather than being dropped:
            # during Qobuz/Tidal Connect the device reports `inputs/qobuz`, and an
            # optimistic guess would assert a source the device is not on.
            if nowplaying.get("source"):
                updates["source_name"] = nowplaying["source"]

        if levels is not None:
            if "volume" in levels:
                with contextlib.suppress(TypeError, ValueError):
                    updates["volume"] = int(levels["volume"]) / 100
            if "mute" in levels:
                with contextlib.suppress(TypeError, ValueError):
                    updates["muted"] = bool(int(levels["mute"]))

        await self._state.update(source="poll", **updates)

    async def start_websocket(self) -> None:
        """Start the WebSocket listener task."""
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.create_task(self._socket_listener())

    async def stop_websocket(self) -> None:
        """Stop the WebSocket listener task."""
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(self._ws_task, timeout=1.0)

    async def _socket_listener(self) -> None:
        """Listen to socket updates from the device."""
        _LOGGER.info("Starting WebSocket listener at %s:%d", self._host, self._ws_port)

        while True:
            writer = None
            self._buffer = ""
            try:
                reader, writer = await asyncio.open_connection(self._host, self._ws_port)
                self._connected = True
                _LOGGER.info("WebSocket connected to %s:%d", self._host, self._ws_port)

                await self.poll_state()

                while True:
                    data = await reader.read(4096)
                    if not data:
                        _LOGGER.warning("WebSocket connection closed by server")
                        break

                    self._buffer += data.decode("utf-8")
                    if len(self._buffer) > MAX_BUFFER_SIZE:
                        _LOGGER.warning("WebSocket buffer exceeded %d bytes; clearing", MAX_BUFFER_SIZE)
                        self._buffer = ""
                        continue

                    await self._drain_buffer()

            except asyncio.CancelledError:
                raise
            except Exception as error:
                _LOGGER.debug(
                    "WebSocket connection failed (%s:%d): %s",
                    self._host,
                    self._ws_port,
                    error,
                )
            finally:
                self._connected = False
                if writer is not None:
                    with contextlib.suppress(Exception):
                        writer.close()
                        await writer.wait_closed()

            jitter = random.uniform(0, self._ws_reconnect_interval * 0.3)
            await asyncio.sleep(self._ws_reconnect_interval + jitter)

    async def _handle_message(self, raw_message: str) -> None:
        """Parse a WebSocket JSON message and update state."""
        try:
            all_state = json.loads(raw_message)
        except json.JSONDecodeError as error:
            _LOGGER.error("Error parsing WebSocket message: %s", error)
            return

        state_data = all_state.get("data", {})
        updates: dict[str, Any] = {}

        track_roles = state_data.get("trackRoles", {})
        media_data = track_roles.get("mediaData", {}).get("metaData", {})
        if "title" in track_roles:
            updates["title"] = track_roles.get("title")
        if "artist" in media_data:
            updates["artist"] = media_data.get("artist")
        if "album" in media_data:
            updates["album"] = media_data.get("album")
        if "icon" in track_roles:
            updates["image_url"] = track_roles.get("icon")

        path = track_roles.get("path") or state_data.get("mediaRoles", {}).get("path")
        if self._silent_live and (
            media_data.get("live") is False or (path and self._silent_path and path != self._silent_path)
        ):
            _LOGGER.debug("Push from another source (%s); live-input silence cleared", path)
            self._silent_live = False
        if path:
            self._last_push_path = path

        playing_state = state_data.get("state")
        if playing_state and not self._silent_live:
            updates["playing_state"] = transport_string_to_ha_state(playing_state)

        duration_ms = state_data.get("status", {}).get("duration")
        if duration_ms is not None:
            with contextlib.suppress(TypeError, ValueError):
                updates["duration"] = float(duration_ms) / 1000

        position_ms = all_state.get("playTime", {}).get("i64_")
        if position_ms is not None and not self._silent_live:
            with contextlib.suppress(TypeError, ValueError):
                updates["position"] = float(position_ms) / 1000

        await self._state.update(source="websocket", **updates)

    async def _get_json(self, endpoint: str, single_attempt: bool = False) -> dict[str, Any]:
        """Get JSON from an endpoint with retries."""
        return await self._request("get", endpoint, single_attempt=single_attempt)

    async def _get_json_safe(self, endpoint: str, single_attempt: bool = False) -> dict[str, Any] | None:
        """Get JSON from an endpoint, returning None on failure."""
        try:
            return await self._get_json(endpoint, single_attempt=single_attempt)
        except NaimConnectionError as error:
            _LOGGER.debug("Cannot reach device at %s for %s: %s", self._host, endpoint, error)
            return None

    async def _request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, str | int | bool] | None = None,
        single_attempt: bool = False,
    ) -> dict[str, Any]:
        """Make an HTTP request with retries.

        `single_attempt` skips the retry/backoff loop for latency-sensitive
        callers like polling, where a single failed attempt should surface
        immediately rather than block for the full retry duration.
        """
        url = f"http://{self._host}:{self._http_port}/{endpoint}"
        request = self._session.get if method == "get" else self._session.put
        max_retries = 1 if single_attempt else self._max_retries

        for retry in range(max_retries):
            try:
                async with request(url, params=params, timeout=self._request_timeout) as response:
                    if response.status == 200:
                        if method == "get":
                            return await response.json()
                        return {}
                    _LOGGER.error("Error response %s from %s %s", response.status, method.upper(), url)
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "Timeout on %s %s (attempt %d/%d)",
                    method.upper(),
                    endpoint,
                    retry + 1,
                    max_retries,
                )
            except aiohttp.ClientError as error:
                _LOGGER.warning(
                    "Client error on %s %s (attempt %d/%d): %s",
                    method.upper(),
                    endpoint,
                    retry + 1,
                    max_retries,
                    error,
                )
            except ValueError as error:
                # A malformed 200 body (e.g. invalid JSON) raises ValueError/
                # json.JSONDecodeError from response.json(); treat it like any
                # other failed attempt instead of letting it escape.
                _LOGGER.warning(
                    "Malformed response body on %s %s (attempt %d/%d): %s",
                    method.upper(),
                    endpoint,
                    retry + 1,
                    max_retries,
                    error,
                )

            if retry < max_retries - 1:
                await asyncio.sleep(2**retry)

        raise NaimConnectionError(f"Failed to request {endpoint} after {max_retries} attempts")

    async def _drain_buffer(self) -> None:
        """Decode and handle complete JSON objects from the socket buffer."""
        while self._buffer:
            self._buffer = self._buffer.lstrip()
            if not self._buffer:
                return
            try:
                _obj, idx = self._decoder.raw_decode(self._buffer)
            except json.JSONDecodeError:
                newline_idx = self._buffer.find("\n")
                if newline_idx == -1:
                    # Genuinely incomplete message; wait for more data.
                    return
                _LOGGER.warning("Discarding undecodable WebSocket data up to next newline")
                self._buffer = self._buffer[newline_idx + 1 :]
                continue

            message = self._buffer[:idx]
            self._buffer = self._buffer[idx:]
            await self._handle_message(message)
