"""Constants for the Naim Control integration."""

DOMAIN = "naim_media_player"
DEFAULT_NAME = "Naim Player"
DEFAULT_ENTITY_ID = "naim_atom"
DEFAULT_PORT = 4545
DEFAULT_HTTP_PORT = 15081
SOCKET_RECONNECT_INTERVAL = 5
VOLUME_STEP = 0.05
DEFAULT_IP = "192.168.1.127"
CONF_VOLUME_STEP = "volume_step"
DEFAULT_VOLUME_STEP = 5
CONF_SOURCES = "sources"
CONF_SERIAL = "serial"
DEFAULT_MODEL = "Naim Atom"

# ─── Poll / push channel controls (added 2026-09-27) ─────────────────────────
# See ~/.kiro/homelab/steering/ndx2-streaming-polling-plan-2026-09-27.md
#
# The NDX2's control server shares its SoC with the audio pipeline and Naim
# buffers only a few seconds. This integration used to hold the device at ~60 HTTP
# requests/minute while playing (measured 2026-09-27: 606 packets/60s on :15081,
# 396 on :4545; 0/0 with the integration disabled), which was implicated in
# Qobuz/Tidal Connect playback delays. Both channels are now configurable.
CONF_POLL_INTERVAL = "poll_interval"
CONF_POLL_ENDPOINTS = "poll_endpoints"
CONF_PUSH_ENABLED = "push_enabled"

# Poll endpoint identifiers:
#   power      — the ONLY field with no push equivalent (the push socket streams
#                nowplaying heartbeats even in standby, so it cannot prove power)
#   nowplaying — duplicated by the push socket for metadata, but the sole writer
#                of `source`, so it is kept: the device reports `inputs/qobuz`
#                during Connect playback and guessing that optimistically would
#                make the entity assert a false source
#   levels     — volume/mute. This NDX2 runs at FIXED full output (measured:
#                volume_level 1.0) because attenuation is done by the SUPERNAIT 3,
#                so the value is a constant by design and re-reading it every
#                minute learns nothing. It is therefore NOT in the recurring set —
#                but it is read ONCE at startup (and on any manual
#                homeassistant.update_entity), so `volume_level` reports the real
#                1.0 rather than the 0.0 it would otherwise be initialised to.
#                Omitting it entirely would publish a false attribute; polling it
#                repeatedly would cost a request a minute for a constant.
POLL_POWER = "power"
POLL_NOWPLAYING = "nowplaying"
POLL_LEVELS = "levels"
POLL_ENDPOINT_OPTIONS = [POLL_POWER, POLL_NOWPLAYING, POLL_LEVELS]

# Default = "Config B": /power + /nowplaying once a minute, push socket on, and a
# one-shot /levels read at startup. ~2 requests/minute against the previous ~60 —
# a ~30x reduction.
DEFAULT_POLL_INTERVAL = 60
DEFAULT_POLL_ENDPOINTS = [POLL_POWER, POLL_NOWPLAYING]
DEFAULT_PUSH_ENABLED = True

# Endpoints read once when the entity is added, on top of the recurring set above.
STARTUP_POLL_ENDPOINTS = [POLL_LEVELS]

# An interval of 0 disables *scheduled* HTTP polling. Note this is not the same as
# zero HTTP traffic: while the push socket is enabled it still runs one poll per
# (re)connect. Disable the push socket too for genuinely zero traffic.
MIN_POLL_INTERVAL = 0
MAX_POLL_INTERVAL = 3600
