"""Constants for VomeSync integration."""
import re

# Integration domain
DOMAIN = "vomesync"

# The version of THIS loaded code — must match manifest.json (a test pins the
# two together). Deliberately a constant rather than a manifest read: after the
# add-on copies a newer build into /config, the file on disk is new but the
# module Home Assistant is running is still old. Comparing this constant with
# the on-disk manifest is how the panel knows a restart is required.
INTEGRATION_VERSION = "0.9.77"

# Configuration keys
CONF_PERSONAL_KEY = "personal_key"
CONF_SERVER_URL = "server_url"
CONF_WEBSOCKET_URL = "websocket_url"
CONF_SWITCHES = "switches"
CONF_SUBSCRIPTIONS = "subscriptions"
CONF_AUTH_MODE = "auth_mode"
CONF_CRYPTO_SEED = "crypto_seed"
CONF_GENERATE_NEW_KEY = "generate_new_key"
CONF_USE_DEFAULT_URLS = "use_default_urls"
CONF_ACCESS_KEY = "access_key"

AUTH_MODE_CRYPTO = "crypto"

# Default configuration
DEFAULT_SERVER_URL = "https://sync.vome.io"
DEFAULT_WEBSOCKET_URL = "wss://sync.vome.io"

# Relay: connect this Home Assistant to a Vome account over an outbound tunnel,
# so Vome (and the home-assistant-mcp server) can broker scoped, audited calls
# to it without any inbound exposure (no public IP / port-forward / Nabu Casa).
CONF_RELAY = "relay"  # options key holding the dict below
CONF_RELAY_SERVER_ID = "server_id"
CONF_RELAY_SECRET = "secret"  # noqa: S105 - dict key, not a secret value
CONF_RELAY_WS_URL = "ws_url"
# Backing up to Vome *without* a relay link.  A hosted VomeHome instance has
# no relay tunnel to itself, so it has no relay secret and never gets one --
# which meant its Home Assistant could not authenticate to the backup agent
# at all.  The portal issues a separate, narrower credential for exactly this
# (``portal/backup_agent_auth.py``): it grants that server's backup storage
# and nothing else, and in particular cannot open a relay tunnel.  Stored
# under its own options key so it is independent of any relay link.
CONF_BACKUP = "backup"  # options key holding the dict below
CONF_BACKUP_SECRET = "secret"  # noqa: S105 - dict key, not a secret value
# The key embeds the server it belongs to, so the user pastes one value and
# we derive the rest rather than asking them to copy an id as well.
BACKUP_SECRET_PREFIX = "vbk_"
CONF_RELAY_LOCAL_TOKEN = "local_token"  # noqa: S105 - optional non-supervised fallback
CONF_RELAY_LOCAL_URL = "local_url"
CONF_RELAY_ESPHOME_URL = "esphome_url"  # optional explicit ESPHome dashboard base URL
# Full-UI forwarding (the paid "friendly domain" remote access).  Off by default
# because it brokers the *entire* Home Assistant browser session — arbitrary
# HTTP plus the frontend's /api/websocket — not just the scoped /api surface the
# assistant uses.  The owner opts in explicitly; Vome still gates who may reach
# the address (login + active subscription) before any byte is tunnelled.
CONF_RELAY_FORWARD_UI = "forward_ui"
# Random ``https://….home.vome.io`` issued with a guest (or free) relay.
# Persisted so the notification, the sensor and the panel can show it after
# the provision call returns.  Distinct from a paid friendly-domain slug.
CONF_RELAY_REMOTE_URL = "remote_url"
# Path-based LAN tunnels on the same friendly domain: ``/t/<slug>/…`` is
# proxied to a configured LAN host:port.  List of route dicts (see lan_routes.py).
# Independent of forward_ui — you can expose a NAS without opening the HA UI.
CONF_RELAY_LAN_ROUTES = "lan_routes"
# Publicly reachable webhooks: an explicit allowlist of Home Assistant webhook
# ids that may be called from the internet via the friendly domain, WITHOUT
# full-UI forwarding and without any login.  This is the Nabu Casa "cloudhook"
# equivalent.  An allowlist rather than a blanket toggle because a webhook id
# *is* the credential — HA authenticates the caller by knowing the id and
# nothing else — so opening the whole /api/webhook/ space would expose every
# webhook the user ever creates, including ones created later by an
# integration they have not thought about.
CONF_RELAY_WEBHOOKS = "webhooks"
# Methods a forwarded webhook may use.  HA registers webhooks for some subset
# of these; anything else is refused before it reaches Core.
WEBHOOK_ALLOWED_METHODS = ("GET", "POST", "PUT", "HEAD")
# Webhook ids HA generates are long random tokens; constrain the shape so a
# crafted id cannot smuggle a path segment or query into the forwarded URL.
WEBHOOK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
WEBHOOK_PATH_PREFIX = "/api/webhook/"
# Cap how many a single install may expose, matching the LAN-route ceiling.
WEBHOOK_MAX = 32

# The portal (account / device-authorisation) lives on vome.io; the relay
# WebSocket lives on sync.vome.io.  The portal tells us the WS URL at link time.
def backup_secret_server_id(secret):
	"""The server id a Vome backup key belongs to, or None if malformed.

	Mirrors ``portal.backup_agent_auth._server_id_from_secret``.  Parsed
	rather than asked for separately: the id is already in the key, and a
	second field is a second thing to get wrong.
	"""
	if not isinstance(secret, str) or not secret.startswith(BACKUP_SECRET_PREFIX):
		return None
	server_id, _, token = secret[len(BACKUP_SECRET_PREFIX):].partition(".")
	if not server_id or not token:
		return None
	return server_id


DEFAULT_PORTAL_URL = "https://vome.io"
DEFAULT_RELAY_WS_URL = "wss://sync.vome.io/ws/relay"
STAGING_RELAY_WS_URL = "wss://dev.sync.vome.io/ws/relay"
RELAY_DEVICE_CODE_PATH = "/api/v1/relay/device/code"
RELAY_DEVICE_TOKEN_PATH = "/api/v1/relay/device/token"
# The health score, for a Home Assistant whose owner has not signed up.
# ``/api/v1/relay/guest`` opens a throwaway link and queues a check in one
# call, so nobody reads a code off one screen and types it into another;
# it answers with relay credentials, a random web address, and a
# ``claim_url`` its owner can open to see the result and decide whether
# to keep it.  Vome deletes the whole run in a day unless they sign in
# — see docs/HEALTH_SCORE.md.
RELAY_GUEST_PATH = "/api/v1/relay/guest"
# The report itself, authenticated by the relay secret we already hold, so
# the findings can live in the house they are about rather than only on
# Vome's website.
AGENT_HEALTH_REPORT_PATH = "/api/sync/agent/health-report"
AGENT_HEALTH_CHECK_PATH = "/api/sync/agent/health-check"
# A free random hostname on a house that is already linked.  Guest
# provision mints one in the same breath as the tunnel; this is the
# retry / device-code-linked path so they still get the URL without
# opening a second shell account.
AGENT_REMOTE_ADDRESS_PATH = "/api/sync/agent/remote-address"
# An MCP key for a coding agent, issued to a Home Assistant with no Vome
# account at all.  ``/api/v1/relay/agent`` is the one unauthenticated call
# — it opens a throwaway link and mints a scoped key in one breath, and
# answers with relay credentials plus a paste-ready ``mcp.json``.  After
# that the key is managed with the relay secret we now hold, on
# ``/api/sync/agent/mcp-key``: read what it grants, re-scope it in place,
# replace a lost one, or revoke the lot.  It ends in two days unless its
# owner signs in — see docs/AGENT_KEY.md.
RELAY_AGENT_PATH = "/api/v1/relay/agent"
AGENT_MCP_KEY_PATH = "/api/sync/agent/mcp-key"
# TURN logins for this home's WebRTC cameras, registered with HA's web_rtc
# so a stream starts when browser and go2rtc cannot reach each other
# directly.  Off (with a reason and when to ask again) until Vome turns it
# on for the home — see ice_servers.py.
AGENT_ICE_SERVERS_PATH = "/api/sync/agent/ice-servers"
# Whether end-to-end remote access is on for this home, and its
# <slug>.e2e.vome.io name — see e2e_remote.py.
AGENT_E2E_PATH = "/api/sync/agent/e2e"
AGENT_E2E_POLICY_PATH = "/api/sync/agent/e2e/policy"
# Count recorder writes locally. The portal used to GET /api/history/period
# for every entity over 24 h, which is why Chatty devices always failed on
# a busy house. This path returns ``{entity_id: count}`` instead.
RECORDER_COUNTS_PATH = "/api/vomesync/health/recorder_counts"
HISTORY_WINDOW_HOURS = 24

# ``options[CONF_RELAY]`` keys written only by a guest run.
CONF_RELAY_GUEST = "guest"
CONF_RELAY_GUEST_EXPIRES = "guest_expires_at"
CONF_RELAY_GUEST_CLAIM_URL = "guest_claim_url"

# ``options[CONF_RELAY]`` keys written only by an account-free agent key.
# Same shape as a guest run and for the same reason: this is a real relay
# link, but it is on a clock, and the panel must never show a temporary
# link as a finished one.
CONF_RELAY_AGENT_TRIAL = "agent_trial"
CONF_RELAY_AGENT_EXPIRES = "agent_trial_expires_at"


def relay_ws_url_for_portal(portal_url: str, offered: str | None = None) -> str:
	"""WebSocket this Home Assistant should dial for the given Vome site.

	Staging used to hand out production ``sync.vome.io``. Never follow that
	when the portal itself is staging — the house looks linked, staging never
	sees the socket.
	"""
	from urllib.parse import urlparse

	raw = (portal_url or "").strip()
	if raw and "://" not in raw:
		raw = "https://" + raw
	host = (urlparse(raw).hostname or "").lower() if raw else ""
	offered = (offered or "").strip()
	if host.startswith("staging.") or ".staging." in host:
		if "dev.sync.vome.io" in offered:
			return offered
		return STAGING_RELAY_WS_URL
	return offered or DEFAULT_RELAY_WS_URL

# Local Home Assistant core API for executing relayed calls.  The Supervisor's
# /core/api proxy is add-on-only — it 401s core's own token — so local core
# calls use a minted long-lived token (see
# relay_client.async_ensure_local_access_token); a configured long-lived token
# is the fallback.  Nothing here uses Core's Supervisor token: ESPHome add-on
# discovery goes through Home Assistant's own Supervisor client
# (relay_client._supervisor_client).
#
# LAST-RESORT fallback only.  Since HA 2026.8 the listen port is a UI setting
# (Settings → System → Network) and new installs default to port 80, so this
# constant is not a safe assumption — relay_client.resolve_local_core_url()
# derives the real one from the running instance and only lands here when it
# cannot (no hass, or the http integration has not started yet).
DEFAULT_LOCAL_CORE_URL = "http://127.0.0.1:8123"

# Relay WebSocket message types + reconnect tuning.
RELAY_WS_MSG_HELLO = "hello"
RELAY_WS_MSG_HA_RPC = "ha_rpc"
RELAY_WS_MSG_HA_RPC_RESPONSE = "ha_rpc_response"
RELAY_WS_MSG_PING = "ping"
RELAY_WS_MSG_PONG = "pong"
RELAY_RECONNECT_DELAY = 5
RELAY_RECONNECT_MAX_DELAY = 60
# After Vome refuses the link outright (HTTP 401 on the upgrade, or close
# code 4001 on a live socket) there is no point dialling every minute: the
# secret is dead until someone links again.  Keep trying, slowly, in case
# the refusal was Vome's mistake.
RELAY_REJECTED_RETRY_DELAY = 900
RELAY_CLOSE_REVOKED = 4001
RELAY_RPC_TIMEOUT = 30
# The longest a WebSocket command that names its own timeout is waited for
# (the relay backend clamps a dispatch to 60 s).
RELAY_WS_MAX_REPLY_TIMEOUT = 58
# Largest body a relayed call returns base64-encoded (expect="base64", e.g. a
# camera still). It crosses the tunnel as one WebSocket message, a third
# bigger than the bytes; a still asked for at a sensible width is well under.
RELAY_RPC_MAX_BINARY_BYTES = 8 * 1024 * 1024
RELAY_ALLOWED_METHODS = ("GET", "POST", "PUT", "DELETE")

# Full-UI forwarding protocol (opt-in, see CONF_RELAY_FORWARD_UI).  The backend
# brokers a whole browser session over the same socket: each browser HTTP
# request is one http_proxy/http_proxy_response pair (bodies base64 so binary
# assets survive JSON), and the frontend WebSocket (/api/websocket) is bridged
# frame-for-frame with ws_open → ws_open_ack/ws_data ↔ ws_data → ws_close.
# Unlike ha_rpc this carries *arbitrary* paths and the browser's own auth — Vome
# injects no token; the user signs in to their Home Assistant as normal.
RELAY_WS_MSG_HTTP_PROXY = "http_proxy"
RELAY_WS_MSG_HTTP_PROXY_RESPONSE = "http_proxy_response"
# A response whose body has not finished arriving goes back in pieces: the
# head on the response above with ``streaming: true``, then chunks, then an
# end.  Abort travels the other way, when the browser stops listening.
RELAY_WS_MSG_HTTP_PROXY_CHUNK = "http_proxy_chunk"
RELAY_WS_MSG_HTTP_PROXY_END = "http_proxy_end"
RELAY_WS_MSG_HTTP_PROXY_ABORT = "http_proxy_abort"
RELAY_WS_MSG_WS_OPEN = "ws_open"
RELAY_WS_MSG_WS_OPEN_ACK = "ws_open_ack"
RELAY_WS_MSG_WS_DATA = "ws_data"
RELAY_WS_MSG_WS_CLOSE = "ws_close"

# LAN TCP tunnels (raw TCP to a LAN device, e.g. RDP — see lan_routes.py's
# "tcp" scheme).  ws_open/ws_data/ws_close above are reused unchanged for the
# byte-pumping itself; these two are only for the component to request a
# short-lived bearer token a local CLI tunnel client can present to the
# backend's /ws/tcp endpoint (see services_remote.mint_lan_tcp_token).
# Failed logins this home saw for itself, reported so its owner can read them
# next to what Vome's edge saw (see login_watch.py).  Fire-and-forget: there is
# no response, and a home whose relay is down simply reports nothing.
RELAY_WS_MSG_ACCESS_EVENTS = "access_events"
# Cap on one batch of reported events.  The backend caps again on its side;
# this one stops a home flooding its own socket during an attack.
ACCESS_EVENTS_MAX_BATCH = 100

RELAY_WS_MSG_MINT_LAN_TCP_TOKEN = "mint_lan_tcp_token"
RELAY_WS_MSG_MINT_LAN_TCP_TOKEN_RESPONSE = "mint_lan_tcp_token_response"
RELAY_MINT_TOKEN_TIMEOUT = 10
LAN_TCP_TOKEN_DEFAULT_TTL = 3600
LAN_TCP_TOKEN_MAX_TTL = 86400
# Forwarding limits/tuning.  Bodies larger than the cap are refused (502) rather
# than buffered unbounded; the frontend WebSocket carries small JSON frames.
RELAY_FORWARD_HTTP_TIMEOUT = 60
RELAY_FORWARD_MAX_BODY = 25 * 1024 * 1024
# Some Home Assistant endpoints answer with a response that never ends --
# /api/hassio/supervisor/logs/follow, anything Server-Sent Events, a camera
# stream.  Forwarding buffers the whole body before replying, so those can
# only ever run out the clock and surface as a blank 502 a minute later,
# with nothing to say which of the two it was.
#
# Reading the body therefore gets its own budget, well under the overall
# timeout, so the browser is told what happened instead of being left to hang
# for a minute.  It still has to be generous enough for a legitimate body up
# to the cap below: 20s for 25 MiB from a local Home Assistant is ample, and
# the connect/response phases keep the remainder of the overall timeout.
RELAY_FORWARD_BODY_TIMEOUT = 20
# Exact path portions (query excluded) a browser WebSocket bridge may open.
RELAY_FORWARD_WS_PATHS = ("/api/websocket",)
# The one non-exact case: Home Assistant's own ingress proxy mounts each
# add-on's WebSocket(s) under a per-session token
# (/api/hassio_ingress/<token>/...), so no fixed path can list them. The
# token is HA-issued and Core's own ingress handler already 404s an
# unknown/expired one; this only constrains the shape so nothing outside
# that namespace is reachable this way.
RELAY_FORWARD_WS_INGRESS_RE = re.compile(r"^/api/hassio_ingress/[A-Za-z0-9_-]+(?:/.*)?$")
# Hop-by-hop headers are connection-scoped and must not be forwarded across the
# tunnel (RFC 7230 §6.1); Host/Content-Length are re-derived by each hop.
RELAY_FORWARD_STRIP_HEADERS = frozenset({
	"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
	"te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
	# aiohttp transparently gunzips the response body on `resp.read()` but
	# leaves the original `Content-Encoding` header on `resp.headers` — if we
	# forwarded it verbatim the browser would try to gunzip already-plain
	# bytes and fail with ERR_CONTENT_DECODING_FAILED.
	"content-encoding",
	# Proxy hops on the *relay's* side of the tunnel.  We reach core over
	# loopback, so it is not behind those proxies and must not be told it is:
	# HA's forwarded middleware answers 400 to every request carrying
	# X-Forwarded-For unless the user set `http.use_x_forwarded_for`, which a
	# stock install has not.  The relay strips these too — dropping them here
	# as well keeps a home safe from any relay that does not.
	"x-forwarded-for",
	"x-forwarded-host",
	"x-forwarded-proto",
	"x-forwarded-port",
	"x-real-ip",
	"forwarded",
})

# Where the last friendly host we served a forwarded request on is remembered
# (in ``hass.data[DOMAIN]``).  The relay knows the public name; core does not,
# and cannot be told it without the user setting it — so observing the traffic
# is the only way the panel can offer to fill it in for them.
FORWARD_HOST_KEY = "_forward_host"

# The relay's nginx names the browser's real host here, because the shared
# wildcard vhost has already rewritten Host by the time it proxies.
FORWARD_HOST_HEADER = "x-ha-original-host"

# An RPC targets either the local HA core REST API ("core", the default) or the
# local ESPHome dashboard ("esphome").  ESPHome flows through the same tunnel so
# the home-assistant-mcp server can list devices and read/write device YAML
# without any inbound exposure.
RELAY_RPC_TARGET_CORE = "core"
RELAY_RPC_TARGET_ESPHOME = "esphome"
# A live watch of some entities' states, for a dashboard that wants changes the
# moment they happen rather than polling (the portal checks the key and names
# the entities; this end reads states through HA's own events, read-only).
RELAY_RPC_TARGET_STATES = "states"
# At most this many entities in one watch, and at most this many watches at once.
RELAY_STATES_MAX_ENTITIES = 200
RELAY_STATES_MAX_WATCHES = 20
# Ids of entities to watch must look like entity ids: nothing else is accepted.
RELAY_STATES_ENTITY_RE = r"^[a-z0-9_]+\.[a-z0-9_]+$"
# Raw files under Home Assistant's config directory.  Hosted homes have no SSH
# and no host shell, so configuration.yaml -- and anything else with no UI
# equivalent -- was unreachable except through a file-editor add-on in a
# browser.  Gated on its own ``ha:files`` scope rather than folded into
# ``ha:config``, so it can be withheld or removed on its own.
RELAY_RPC_TARGET_FILES = "files"
# Exact path portions of the file API.  ``/read`` and ``/list`` take
# ``?path=``; ``/write`` takes the same plus a JSON body; ``/delete`` (POST
# only) removes one file; ``/move`` (POST only) renames one file,
# ``?path=<from>&to=<to>&overwrite=0|1``.  ``/media_list`` and ``/media_read``
# (GET only) are the same as ``/list`` and ``/read`` but rooted at Home
# Assistant's media folder, and read-only: nothing writes there.  A component
# older than an op refuses it as non-allowlisted, which is the version guard.
FILES_ALLOWED_PATHS = (
	"/list", "/read", "/write", "/delete", "/move", "/media_list", "/media_read",
)
FILES_POST_ONLY_PATHS = ("/delete", "/move")
FILES_MEDIA_PATHS = ("/media_list", "/media_read")
# What ``/delete`` and ``/move`` protect, what is never served, and the write
# cap live in file_ops, which the Vome app shares for the YAML it writes.
from .file_ops import (  # noqa: E402
	DELETE_PROTECTED as FILES_DELETE_PROTECTED,
	DENIED_DIRS as FILES_DENIED_DIRS,
	MAX_WRITE_BYTES as FILES_MAX_WRITE_BYTES,
)
FILES_ALLOWED_METHODS = ("GET", "POST")
# Caps.  A config file is kilobytes; anything near these is not one, and the
# relay frame carries the whole body.
FILES_MAX_READ_BYTES = 2 * 1024 * 1024
# A media file (a snapshot, a sound, a recording) is bigger than a config file,
# but it still crosses the relay as one frame: base64 makes it a third bigger
# and JSON wraps that, so 5 MiB arrives at about 6.7 MB, under the 8 MiB the
# relay already carries for a camera still (RELAY_RPC_MAX_BINARY_BYTES).
FILES_MAX_MEDIA_READ_BYTES = 5 * 1024 * 1024
# Listing is for finding a file to edit, not for walking a media library.
FILES_MAX_ENTRIES = 500
RELAY_RPC_TARGET_WEBSOCKET = "websocket"

# Allowlisted Home Assistant WebSocket commands for brokered Lovelace dashboard
# access (must match portal/ha_ws_command.py).
LOVELACE_WS_READ_COMMANDS = frozenset({
	"lovelace/dashboards/list",
	"lovelace/config",
})
LOVELACE_WS_WRITE_COMMANDS = frozenset({
	"lovelace/config/save",
	"lovelace/dashboards/create",
	"lovelace/dashboards/delete",
	"lovelace/dashboards/update",
})
LOVELACE_WS_ALLOWED_COMMANDS = LOVELACE_WS_READ_COMMANDS | LOVELACE_WS_WRITE_COMMANDS

# Portal validates scope before dispatch; the relay accepts any well-formed HA
# WebSocket command type (full mode for registries, etc.) -- except these.
# ``auth/*`` mints Home Assistant credentials (a long-lived token, a signed
# URL); the portal refuses them to every key since October 2026, and the
# home refuses them too, so a portal that got it wrong could not hand out a
# token that works on this Home Assistant without Vome in the middle.
WS_COMMAND_DENIED_PREFIXES = ("auth/",)
WS_COMMAND_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]*/[a-z0-9_./-]{0,120}$")

# Home Assistant's WebSocket API reports errors with *string* codes --
# "unknown_command", "not_found" and so on -- never numbers. Relaying one as an
# HTTP status therefore needs a mapping; calling int() on it raises, and because
# that escaped the per-request handler it used to tear down the whole tunnel
# rather than failing the single call that caused it.
WS_ERROR_STATUS: dict[str, int] = {
	"unauthorized": 401,
	"not_allowed": 403,
	"not_found": 404,
	"id_reuse": 400,
	"invalid_format": 400,
	"unknown_command": 400,
	"not_supported": 501,
	"template_error": 500,
	"home_assistant_error": 500,
	"unknown_error": 500,
	"timeout": 504,
}
RELAY_WS_MAX_COMMAND_BYTES = 2_000_000
# The largest answer to one WebSocket command that is passed on. aiohttp's own
# default is 4 MiB, and a big home's Marketplace list is past that (4.86 MB,
# GamlaBio, 29 Dec 2026). Vome's end takes frames up to 16 MiB, and this
# travels inside one as an escaped string, which has its own limit: a frame
# over the 16 MiB would close the relay connection instead of failing one call.
RELAY_WS_MAX_REPLY_BYTES = 8 * 1024 * 1024
RELAY_WS_MAX_ESCAPED_BYTES = 15 * 1024 * 1024

# ESPHome dashboard: discovered via the Supervisor add-on API on HAOS / Supervised
# installs, or set explicitly (CONF_RELAY_ESPHOME_URL).  The REST subset rides
# ha_rpc (request/response); the streaming build commands are WebSocket command
# channels on the dashboard and ride ws_open/ws_data/ws_close instead — see
# ESPHOME_STREAM_COMMANDS below.
ESPHOME_DEFAULT_PORT = 6052
ESPHOME_WEB_PORT_KEY = "6052/tcp"  # the add-on's optional direct web port mapping
# Exact path portions (query excluded) of the brokered ESPHome REST subset —
# matched exactly, never as prefixes, so /devices-x or /edit/../delete are refused.
# ``/edit`` is kept as the *relay's* contract even though ESPHome deleted the
# endpoint: relay_client translates it to the dashboard's /ws config commands,
# so the portal and MCP above keep working unchanged (see esphome_ws.py).
# ``/migrate`` is ours, not the dashboard's: relay_client answers it by asking
# the dashboard which rename rules a device's YAML still needs. ESPHome shows
# these as a "Config migration available" banner in its own UI, which an agent
# never sees — so it silently keeps editing deprecated spellings.
ESPHOME_ALLOWED_PATHS = (
	"/devices",
	"/version",
	"/edit",
	"/migrate",
	# Vome-invented: the component turns this into Device Builder
	# ``remote_build/preview_pair`` + ``remote_build/request_pair``.
	"/vome-remote-build",
)
ESPHOME_ALLOWED_METHODS = ("GET", "POST")
# Pairing a WAN build server is a Noise handshake from the house to Vome;
# 30s (RELAY_RPC_TIMEOUT) is tight once the Pi is on a slow uplink.
ESPHOME_REMOTE_BUILD_TIMEOUT = 45
ESPHOME_REMOTE_BUILD_PATH = "/vome-remote-build"
# The ESPHome commands Vome exposes.  Each maps to a command on the dashboard's
# multiplexed ``/ws`` API (see esphome_ws.py), which replaced the old
# per-command WebSockets; output is translated back into the
# ``{"event": "line"}`` / ``{"event": "exit"}`` frames the relay carries.
#
# The component composes each request itself from the validated command and
# configuration rather than forwarding whatever the caller sent, so a compromised
# or buggy caller cannot drive arbitrary commands on a dashboard that has no auth
# of its own.  Matched exactly — never as a prefix.
# What the Device Builder's /ws API actually offers us (see esphome_ws.py).
# "run" is gone: it was compile+upload+logs on the old dashboard and has no
# equivalent command — callers use upload, then logs.
ESPHOME_STREAM_COMMANDS = ("validate", "compile", "upload", "logs", "clean")
# A clean ESP-IDF build downloads a toolchain before it compiles anything, so
# the ceiling here is "a first build on a cold cache", not "a normal build".
ESPHOME_STREAM_TIMEOUT = 1800
# ESPHome configuration filenames, e.g. ``living-room.yaml``.  Strict, so the
# value can never escape the frame the component builds around it.
ESPHOME_CONFIG_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# ESPHome's shared secrets file, which the config paths refuse outright.
# Everything a device authenticates with lives here -- wifi PSK, API encryption
# keys, OTA passwords -- so serving it would let a read-only token walk off with
# the credentials to the whole fleet, and writing it would let one silently swap
# them. Devices reference secrets by name (``!secret wifi_password``); an agent
# never needs their values to edit a device's YAML.
ESPHOME_SECRETS_FILENAME = "secrets.yaml"
# Supervisor add-on state: only a *started* add-on is reachable, so discovery
# must check this rather than surface an opaque connect error.
ESPHOME_ADDON_STATE_STARTED = "started"
# The official add-on is host-networked with the web port disabled by default;
# its dashboard is served on a dynamic ingress port whose nginx only admits the
# Supervisor and 127.0.0.1.  Core is host-networked too, so localhost is the
# admitted route (this mirrors the add-on's own hassio discovery payload).
ESPHOME_INGRESS_HOST = "127.0.0.1"

# Switch configuration keys
CONF_SWITCH_UID = "uid"
CONF_SWITCH_NAME = "name"
CONF_SWITCH_DESCRIPTION = "description"
CONF_SWITCH_LOCATION = "location"
CONF_SWITCH_CATEGORY = "category"
CONF_SWITCH_PUBLICIZE = "publicize"
CONF_SWITCH_LINK = "link"
CONF_SWITCH_ICON_URL = "icon_url"
CONF_SWITCH_BANNER_URL = "banner_url"
CONF_CAPTCHA_TOKEN = "captcha_token"
CONF_SWITCH_ADVANCED = "advanced_fields"
CONF_SHOW_SIGNING_KEY_AFTER = "show_signing_key_after"

# Categories
SWITCH_CATEGORIES = [
	"Community",
	"Personal",
	"Event",
	"Transport",
	"Government",
	"Holiday",
	"Weather",
	"IsUp",
	"Test",
	"Other"
]

# API endpoints
API_GENERATE_KEY = "/api/generate-key"
API_CREATE_SWITCH = "/api/create-switch"
API_TOGGLE_SWITCH = "/api/toggle/{uid}"
API_GET_STATUS = "/api/status/{uid}"
API_MY_SWITCHES = "/api/my-switches"
API_PUBLIC_SWITCHES = "/api/public-switches"

# API v2 (crypto identity)
API_V2_CREATE_SWITCH = "/api/v2/switch"
API_V2_MY_SWITCHES = "/api/v2/my-switches"
API_V2_SET_STATE = "/api/v2/switch/{uid}/state"
API_V2_UPDATE_SWITCH = "/api/v2/switch/{uid}"
API_V2_ACCESS_KEYS_CREATE = "/api/v2/switch/{uid}/access-keys"
API_V2_ACCESS_KEYS_LIST = "/api/v2/switch/{uid}/access-keys/list"
API_V2_ACCESS_KEYS_REVOKE = "/api/v2/switch/{uid}/access-keys/revoke"
API_V2_ACCESS_KEYS_PAUSE = "/api/v2/switch/{uid}/access-keys/pause"
API_V2_ACCESS_KEYS_PERMISSIONS = "/api/v2/switch/{uid}/access-keys/permissions"
API_V2_TOGGLE = "/api/v2/switch/{uid}/toggle"
API_V2_OWNER_TIER = "/api/v2/owner/tier"
API_V2_OWNER_PREMIUM = "/api/v2/owner/premium"
API_V2_OWNER_BILLING_PORTAL = "/api/v2/owner/billing-portal"
# Switch extras (docs/SWITCH_EXTRAS.md in the server repository): taking
# payments through Stripe Connect, and reward offers.
API_V2_OWNER_CONNECT = "/api/v2/owner/connect"
API_V2_OWNER_CONNECT_STATUS = "/api/v2/owner/connect/status"
API_V2_OWNER_REWARD_CLAIMS = "/api/v2/owner/reward-claims"
API_V2_OWNER_MY_REWARDS = "/api/v2/owner/my-rewards"
API_V2_REWARD_CLAIM = "/api/v2/switch/{uid}/reward-claims"

# Options key: claim a subscribed switch's reward after its linked entities
# really switched.  Off unless the owner turns it on.
CONF_CLAIM_REWARDS = "claim_rewards"

# Fired on every change pushed over the WebSocket, owned or subscribed.
EVENT_STATE_CHANGED = "vomesync_state_changed"

# WebSocket message types
WS_MSG_STATE_UPDATE = "state_update"
WS_MSG_ERROR = "error"
WS_MSG_PING = "ping"
WS_MSG_PONG = "pong"
WS_MSG_SUBSCRIBE = "subscribe"
WS_MSG_UNSUBSCRIBE = "unsubscribe"

# Update intervals
UPDATE_INTERVAL_SECONDS = 30
WEBSOCKET_RECONNECT_DELAY = 5

# Entity attributes
ATTR_SWITCH_UID = "switch_uid"
ATTR_NAME = "name"
ATTR_DESCRIPTION = "description"
ATTR_LOCATION = "location"
ATTR_CATEGORY = "category"
ATTR_PUBLICIZE = "publicize"
ATTR_LINK = "link"
ATTR_ICON_URL = "icon_url"
ATTR_BANNER_URL = "banner_url"
ATTR_TOGGLE_COUNT = "toggle_count"
ATTR_LAST_TOGGLED = "last_toggled"
ATTR_CREATED_AT = "created_at"
ATTR_LAST_TOGGLED_TS = "last_toggled_ts"
ATTR_CREATED_AT_TS = "created_at_ts"
ATTR_IS_OWNER = "is_owner"
DEFAULT_SWITCH_NAME = "Unnamed switch"
FREE_TIER_MAX_SUBSCRIPTIONS = 10

# Device info
DEVICE_MANUFACTURER = "Vortitron"
DEVICE_MODEL_OWNED = "Vome Switch"
DEVICE_MODEL_REMOTE = "Vome Remote Switch"
