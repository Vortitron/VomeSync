"""Relay client — connect this Home Assistant to Vome over an outbound tunnel.

This is the component side of the "Connect your own Home Assistant" feature.  It
lets a user's own Home Assistant be brokered by Vome — and therefore by the
``home-assistant-mcp`` server inside Cursor / VS Code — **without any inbound
exposure**: no public IP, no port-forwarding, no Nabu Casa.

How it works:
  * We dial out to ``wss://sync.vome.io/ws/relay`` and authenticate with a
    per-instance relay secret obtained from the device-authorisation flow.
  * Vome pushes ``ha_rpc`` requests (a method + ``/api/...`` path + body) down the
    socket; we execute each against the LOCAL Home Assistant core REST API and
    reply with ``ha_rpc_response``.
  * Local execution authenticates with a long-lived access token the component
    mints for the owner user via ``hass.auth`` (works on every install type —
    the Supervisor's ``/core/api`` proxy rejects core's own token with a 401,
    so it cannot be used from a custom component).  A manually configured
    token + URL (the "alternative connection" options) overrides the minted
    one for unusual setups (custom ``server_host``, TLS on the local API…).

Security: only ``/api/...`` paths are executed; the same scoped, audited Vome
token + server-side deny-list that guards a Vome VM guards this transport too —
this client just carries the request, it does not widen what is permitted.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from contextlib import suppress
from datetime import timedelta
from typing import Any, Awaitable, Optional
from urllib.parse import unquote, urlparse

from pathlib import Path

import aiohttp
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import app_channel, file_ops
from .const import (
	CONF_RELAY,
	CONF_RELAY_ESPHOME_URL,
	CONF_RELAY_FORWARD_UI,
	CONF_RELAY_LAN_ROUTES,
	CONF_RELAY_LOCAL_TOKEN,
	CONF_RELAY_WEBHOOKS,
	CONF_RELAY_LOCAL_URL,
	CONF_RELAY_SECRET,
	CONF_RELAY_SERVER_ID,
	CONF_RELAY_WS_URL,
	DEFAULT_LOCAL_CORE_URL,
	DEFAULT_PORTAL_URL,
	DEFAULT_RELAY_WS_URL,
	DOMAIN,
	RELAY_CLOSE_REVOKED,
	RELAY_REJECTED_RETRY_DELAY,
	ESPHOME_ADDON_STATE_STARTED,
	ESPHOME_ALLOWED_METHODS,
	ESPHOME_ALLOWED_PATHS,
	ESPHOME_CONFIG_RE,
	ESPHOME_DEFAULT_PORT,
	ESPHOME_SECRETS_FILENAME,
	ESPHOME_STREAM_COMMANDS,
	ESPHOME_STREAM_TIMEOUT,
	ESPHOME_INGRESS_HOST,
	ESPHOME_REMOTE_BUILD_PATH,
	ESPHOME_REMOTE_BUILD_TIMEOUT,
	ESPHOME_WEB_PORT_KEY,
	LAN_TCP_TOKEN_DEFAULT_TTL,
	RELAY_ALLOWED_METHODS,
	AGENT_HEALTH_CHECK_PATH,
	AGENT_HEALTH_REPORT_PATH,
	AGENT_REMOTE_ADDRESS_PATH,
	RELAY_DEVICE_CODE_PATH,
	RELAY_DEVICE_TOKEN_PATH,
	RELAY_AGENT_PATH,
	AGENT_MCP_KEY_PATH,
	RELAY_GUEST_PATH,
	RELAY_FORWARD_HTTP_TIMEOUT,
	RELAY_FORWARD_MAX_BODY,
	RELAY_FORWARD_BODY_TIMEOUT,
	FORWARD_HOST_HEADER,
	FORWARD_HOST_KEY,
	RELAY_FORWARD_STRIP_HEADERS,
	RELAY_FORWARD_WS_PATHS,
	RELAY_FORWARD_WS_INGRESS_RE,
	RELAY_MINT_TOKEN_TIMEOUT,
	RELAY_RECONNECT_DELAY,
	RELAY_RECONNECT_MAX_DELAY,
	FILES_ALLOWED_METHODS,
	FILES_ALLOWED_PATHS,
	FILES_DENIED_DIRS,
	FILES_MAX_MEDIA_READ_BYTES,
	FILES_MAX_READ_BYTES,
	FILES_MEDIA_PATHS,
	FILES_POST_ONLY_PATHS,
	RELAY_RPC_TARGET_ESPHOME,
	RELAY_RPC_TARGET_FILES,
	RELAY_RPC_TARGET_WEBSOCKET,
	RELAY_RPC_MAX_BINARY_BYTES,
	RELAY_RPC_TIMEOUT,
	RELAY_WS_MAX_REPLY_TIMEOUT,
	RELAY_WS_MAX_COMMAND_BYTES,
	RELAY_WS_MAX_ESCAPED_BYTES,
	RELAY_WS_MAX_REPLY_BYTES,
	WS_COMMAND_DENIED_PREFIXES,
	WS_COMMAND_TYPE_RE,
	WS_ERROR_STATUS,
	RELAY_WS_MSG_HA_RPC,
	RELAY_WS_MSG_HA_RPC_RESPONSE,
	RELAY_WS_MSG_HELLO,
	RELAY_WS_MSG_HTTP_PROXY,
	RELAY_WS_MSG_HTTP_PROXY_RESPONSE,
	RELAY_WS_MSG_HTTP_PROXY_ABORT,
	RELAY_WS_MSG_HTTP_PROXY_CHUNK,
	RELAY_WS_MSG_HTTP_PROXY_END,
	ACCESS_EVENTS_MAX_BATCH,
	RELAY_WS_MSG_ACCESS_EVENTS,
	RELAY_WS_MSG_MINT_LAN_TCP_TOKEN,
	RELAY_WS_MSG_MINT_LAN_TCP_TOKEN_RESPONSE,
	RELAY_WS_MSG_PING,
	RELAY_WS_MSG_PONG,
	RELAY_WS_MSG_WS_CLOSE,
	RELAY_WS_MSG_WS_DATA,
	RELAY_WS_MSG_WS_OPEN,
	RELAY_WS_MSG_WS_OPEN_ACK,
	RELAY_RPC_TARGET_STATES,
	RELAY_STATES_ENTITY_RE,
	RELAY_STATES_MAX_ENTITIES,
	RELAY_STATES_MAX_WATCHES,
)
from .login_watch import LoginWatcher
from .webhooks import is_forwardable_webhook, normalise_webhooks
from . import remote_auth_guard
from .esphome_ws import WS_PATH, EsphomeWsError, EsphomeWsSession, normalize_pin
from .lan_routes import (
	ROUTE_HOST,
	ROUTE_PORT,
	ROUTE_SCHEME,
	find_route,
	normalise_routes,
	parse_lan_path,
	rewrite_response_headers,
	route_allows_websocket,
	route_base_url,
)

_LOGGER = logging.getLogger(__name__)

_RELAYS_KEY = "_relays"
# Dispatcher signal: ``(entry_id, connected)`` whenever a relay tunnel opens
# or closes.  The "Remote access" binary sensor listens for it.
SIGNAL_RELAY_STATE = f"{DOMAIN}_relay_state"
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)

# Client name of the long-lived access token we mint for local API calls.  It
# shows up under the owner's profile → Security → long-lived access tokens.
RELAY_TOKEN_CLIENT_NAME = "Vome relay"
_RELAY_TOKEN_LIFETIME = timedelta(days=3650)


# ── Full-UI forwarding helpers (shared by request + response paths) ──────────

def _normalise_header_input(headers: Any) -> list[tuple[str, str]]:
	"""Accept headers as a dict, a multidict view, or a list/iterable of pairs.

	Returns ``(name, value)`` tuples.  The backend sends a list of pairs to
	preserve duplicates (notably several ``Set-Cookie``); the local response
	arrives as ``CIMultiDict.items()`` (a *view*, not a list).  Both — plus a
	plain dict — must work, so accept any non-string iterable of pairs.
	"""
	if isinstance(headers, dict):
		return [(str(k), str(v)) for k, v in headers.items()]
	if headers is None or isinstance(headers, (str, bytes)):
		return []
	try:
		pairs = list(headers)
	except TypeError:
		return []
	return [
		(str(p[0]), str(p[1]))
		for p in pairs
		if isinstance(p, (list, tuple)) and len(p) >= 2
	]


def _filter_forward_headers(pairs: Any) -> list[list[str]]:
	"""Return ``[[name, value], …]`` with hop-by-hop headers removed.

	Hop-by-hop headers (RFC 7230 §6.1) describe a single transport hop and must
	not be tunnelled; ``Host``/``Content-Length`` are re-derived by each hop.
	Used for both the inbound browser request and the local HA response.
	"""
	out: list[list[str]] = []
	for name, value in _normalise_header_input(pairs):
		if name.lower() in RELAY_FORWARD_STRIP_HEADERS:
			continue
		out.append([name, value])
	return out


class _StreamSink:
	"""Carries one forwarded response back in pieces instead of all at once.

	Used only for a body that has not finished arriving by the time the read
	budget runs out. Everything that completes promptly still goes back whole,
	which keeps the ordinary path -- and the header rewriting that happens
	after it -- exactly as it was.
	"""

	def __init__(self, client, ws, request_id):
		self._client = client
		self._ws = ws
		self._request_id = request_id
		self.started = False
		self.aborted = False

	async def begin(self, status: int, headers: Any) -> None:
		"""Send the head. The body follows as chunks."""
		self.started = True
		await self._client._send(self._ws, {
			"type": RELAY_WS_MSG_HTTP_PROXY_RESPONSE,
			"requestId": self._request_id,
			"status": status,
			"headers": headers,
			"streaming": True,
		})

	async def chunk(self, data: bytes) -> None:
		if self.aborted or not data:
			return
		await self._client._send(self._ws, {
			"type": RELAY_WS_MSG_HTTP_PROXY_CHUNK,
			"requestId": self._request_id,
			"dataB64": base64.b64encode(data).decode("ascii"),
		})

	async def finish(self, error: Optional[str] = None) -> None:
		message: dict[str, Any] = {
			"type": RELAY_WS_MSG_HTTP_PROXY_END,
			"requestId": self._request_id,
		}
		if error:
			message["error"] = error
		await self._client._send(self._ws, message)


async def _read_forwardable_body(
	resp, *, sink: Optional["_StreamSink"] = None
) -> tuple[Optional[bytes], Optional[str]]:
	"""Read a response body the relay can actually carry.

	Returns ``(body, None)`` or ``(None, reason)``.

	``resp.read()`` waits for the body to end.  A Home Assistant endpoint whose
	body never ends -- ``/api/hassio/supervisor/logs/follow``, Server-Sent
	Events, a camera stream -- therefore consumed the whole forward timeout and
	surfaced as a blank 502 a minute later, indistinguishable from the instance
	being down.  Forwarding buffers whole responses, so these genuinely cannot
	be carried; the point here is to say so straight away and say which it is.

	Server-Sent Events announce themselves in the content type, so those are
	refused outright.  Everything else gets a read budget well short of the
	overall timeout: a body still arriving after that is either a stream or so
	slow it is not worth waiting on, and either way the browser is better told
	than left hanging.  A declared Content-Length over the cap is refused
	before a byte is read, rather than after buffering 25 MiB.
	"""
	content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
	is_event_stream = content_type == "text/event-stream"

	declared = resp.headers.get("Content-Length")
	declared_over_cap = (
		declared is not None
		and declared.strip().isdigit()
		and int(declared) > RELAY_FORWARD_MAX_BODY
	)

	if sink is None:
		# No way to send a body in pieces: refuse what cannot be buffered, and
		# say which of the two it is rather than running out the clock.
		if is_event_stream:
			return None, (
				"That page streams updates continuously, which cannot be carried "
				"over the relay."
			)
		if declared_over_cap:
			return None, "Response body too large to forward."
		try:
			raw = await asyncio.wait_for(resp.read(), timeout=RELAY_FORWARD_BODY_TIMEOUT)
		except asyncio.TimeoutError:
			return None, (
				"That page did not finish loading. It may stream continuously, like "
				"a live log or a camera feed, which cannot be carried over the relay."
			)
		if len(raw) > RELAY_FORWARD_MAX_BODY:
			return None, "Response body too large to forward."
		return raw, None

	headers = _filter_forward_headers(resp.headers.items())

	# Known up front to be uncarryable whole: start streaming without waiting
	# to find out the slow way.
	if is_event_stream or declared_over_cap:
		await sink.begin(resp.status, headers)
		await _pump(resp, sink)
		return None, None

	# Otherwise buffer, but only for as long as the budget allows. A body that
	# finishes in time goes back whole, so the ordinary path -- and everything
	# that happens to a whole response afterwards -- is untouched. One that
	# does not is handed over mid-flight, keeping what has already been read.
	chunks: list[bytes] = []
	total = 0
	deadline = asyncio.get_event_loop().time() + RELAY_FORWARD_BODY_TIMEOUT
	while True:
		remaining = deadline - asyncio.get_event_loop().time()
		if remaining <= 0:
			break
		try:
			chunk = await asyncio.wait_for(resp.content.readany(), timeout=remaining)
		except asyncio.TimeoutError:
			break
		if not len(chunk):
			return b"".join(chunks), None
		chunks.append(chunk)
		total += len(chunk)
		if total > RELAY_FORWARD_MAX_BODY:
			break

	await sink.begin(resp.status, headers)
	for chunk in chunks:
		await sink.chunk(chunk)
	await _pump(resp, sink)
	return None, None


async def _pump(resp, sink: "_StreamSink") -> None:
	"""Send the rest of a response body as chunks until it ends or is aborted."""
	while not sink.aborted:
		chunk = await resp.content.readany()
		if not len(chunk):
			return
		await sink.chunk(chunk)


# ── Local core URL resolution ────────────────────────────────────────────────
#
# Home Assistant 2026.8 made the HTTP listen port a first-class UI setting
# (Settings → System → Network) and switched new installs to port 80, so a
# hardcoded ``127.0.0.1:8123`` is no longer a safe assumption — and it never was
# for installs that terminate TLS locally or bind to a single interface.  Resolve
# it from the running instance on every use instead of caching it at setup: the
# port can now change under a live relay, and the five-minute auto-rollback means
# it can change twice in quick succession.  Getting this wrong is silent — the
# relay stays connected and reports healthy while every dispatched request fails.

# Addresses that mean "this machine" — if HA binds to one of these (or to
# nothing, i.e. all interfaces) then loopback is listening and is the safe dial.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"})

# A bare hostname, nothing else — this value is offered to the user as the
# address to publish as their external URL, so it must not be able to smuggle a
# path, credentials or a second host into that field.
_SAFE_FORWARD_HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def _local_host(server_host: Any) -> str:
	"""Return the host to dial for a locally bound Home Assistant.

	``server_host`` is unset on most installs (all interfaces).  2026.8's network
	page lets a user bind to one specific interface instead, in which case
	loopback is *not* listening and we have to dial the bound address.
	"""
	if isinstance(server_host, str):
		hosts = [server_host]
	elif isinstance(server_host, (list, tuple, set)):
		hosts = [host for host in server_host if isinstance(host, str)]
	else:
		hosts = []
	if not hosts or any(host in _LOOPBACK_HOSTS for host in hosts):
		return "127.0.0.1"
	host = hosts[0]
	return f"[{host}]" if ":" in host else host


def _internal_url_base(hass: HomeAssistant) -> Optional[str]:
	"""Return ``scheme://netloc`` of hass.config.internal_url, if it is usable."""
	internal_url = getattr(getattr(hass, "config", None), "internal_url", None)
	if isinstance(internal_url, str) and internal_url:
		parsed = urlparse(internal_url)
		if parsed.scheme in ("http", "https") and parsed.netloc:
			return f"{parsed.scheme}://{parsed.netloc}"
	return None


def _derive_local_core_url(hass: HomeAssistant) -> Optional[str]:
	"""Derive the local core base URL from the running instance, or ``None``."""
	http = getattr(hass, "http", None)
	api = getattr(getattr(hass, "config", None), "api", None)

	# hass.http is the actual server object, so its port is what is really bound;
	# hass.config.api carries the same value and survives as a fallback.  Take
	# the scheme from whichever of the two supplied the port rather than OR-ing
	# them: they describe the same server, so if they ever disagree the one we
	# trusted for the port is the one to trust for the scheme too.
	port = getattr(http, "server_port", None)
	if isinstance(port, int):
		use_ssl = bool(getattr(http, "ssl_certificate", None))
	else:
		port = getattr(api, "port", None)
		use_ssl = bool(getattr(api, "use_ssl", False))

	# An instance terminating its own TLS holds a certificate for a *hostname*,
	# so https://127.0.0.1:port would fail verification even though the port is
	# right.  internal_url is the name the user gave it — prefer that when set.
	if use_ssl:
		internal = _internal_url_base(hass)
		if internal and internal.startswith("https://"):
			return internal

	if isinstance(port, int) and 0 < port < 65536:
		scheme = "https" if use_ssl else "http"
		return f"{scheme}://{_local_host(getattr(http, 'server_host', None))}:{port}"

	# Last resort before the constant: whatever the user told HA to call itself.
	return _internal_url_base(hass)


def resolve_local_core_url(
	hass: Optional[HomeAssistant], override: Optional[str] = None
) -> str:
	"""Return the base URL of this Home Assistant's own HTTP API.

	``override`` (the ``local_url`` relay option) always wins: derivation can be
	wrong behind unusual setups, and support needs a way to correct it without a
	code change.
	"""
	if override:
		return str(override).rstrip("/")
	if hass is not None:
		# Resolution must never be the reason the relay stops working.
		with suppress(Exception):
			derived = _derive_local_core_url(hass)
			if derived:
				return derived
	return DEFAULT_LOCAL_CORE_URL


def describe_local_core_url(
	hass: Optional[HomeAssistant], override: Optional[str] = None
) -> tuple[str, str]:
	"""Return ``(url, source)`` where source is override / detected / fallback.

	The panel shows this because a wrong local URL is otherwise invisible: the
	relay connects, the status is green, and only the dispatched calls fail.
	"fallback" specifically means detection did not work and we are guessing —
	which is the state worth telling somebody about.
	"""
	if override:
		return str(override).rstrip("/"), "override"
	if hass is not None:
		with suppress(Exception):
			derived = _derive_local_core_url(hass)
			if derived:
				return derived, "detected"
	return DEFAULT_LOCAL_CORE_URL, "fallback"


def _ws_error_status(err: Any) -> int:
	"""HTTP status for a Home Assistant WebSocket error payload.

	Home Assistant reports WebSocket failures with a *string* code --
	``unknown_command``, ``not_found``, ``unauthorized`` -- so there is nothing
	to parse as a number. This used to be ``int(err["code"])``, which raised
	ValueError on every one of them; that escaped the per-request handler and
	reached the reconnect loop, so an unsupported command dropped the whole
	tunnel instead of failing the one call.

	Unrecognised codes fall back to 400 rather than raising, because a status
	nobody anticipated is still better than no remote access.
	"""
	if not isinstance(err, dict):
		return 400
	code = err.get("code")
	if isinstance(code, bool):  # bool is an int subclass; not a status
		return 400
	if isinstance(code, int):
		return code if 100 <= code <= 599 else 400
	if isinstance(code, str):
		mapped = WS_ERROR_STATUS.get(code.strip().lower())
		if mapped is not None:
			return mapped
		try:  # a numeric string is still a usable status
			numeric = int(code)
		except ValueError:
			return 400
		return numeric if 100 <= numeric <= 599 else 400
	return 400


def _to_ws_url(base_url: Optional[str], path: str) -> str:
	"""Map an ``http(s)`` base + path to the matching ``ws(s)://`` URL."""
	base = (base_url or DEFAULT_LOCAL_CORE_URL).rstrip("/")
	if base.startswith("https://"):
		base = "wss://" + base[len("https://"):]
	elif base.startswith("http://"):
		base = "ws://" + base[len("http://"):]
	return base + path


def _json_refusal(
	message: str, *, error: Optional[str] = None,
) -> tuple[int, list, str, None]:
	"""A 403 shaped like core's own, for a request we refuse to forward."""
	body: dict[str, str] = {"message": message}
	if error:
		body = {"error": error, "error_description": message}
	return (
		403,
		[["Content-Type", "application/json"]],
		base64.b64encode(json.dumps(body).encode()).decode("ascii"),
		None,
	)


def _safe_path_portion(path: Any) -> Optional[str]:
	"""Return the path portion (before any query string) of a relayed path,
	or ``None`` when it is not a clean absolute path.

	Dot segments are rejected — literal or percent-encoded — because the HTTP
	client normalises ``..`` when building the URL, so ``/api/../auth/x`` would
	otherwise pass a ``startswith("/api/")`` check yet reach ``/auth/x``.
	"""
	if not isinstance(path, str) or not path.startswith("/"):
		return None
	portion = path.split("?", 1)[0]
	for segment in portion.split("/"):
		if segment in (".", "..") or unquote(segment) in (".", ".."):
			return None
	return portion


_FQDN_RE = re.compile(
	r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
	r"(?:\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_PRIVATE_V4_RE = re.compile(
	r"^(?:10\.|127\.|169\.254\.|192\.168\.|172\.(?:1[6-9]|2[0-9]|3[0-1])\.)"
)


def _valid_public_build_host(hostname: str) -> bool:
	"""True when a Device Builder would be pairing with a public compile host.

	Loopback, ``.local``, and RFC1918 addresses would pair this home with
	whatever answered on the house LAN — not a Vome box.
	"""
	host = (hostname or "").strip().lower().rstrip(".")
	if not host or len(host) > 253:
		return False
	if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
		return False
	if re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
		if _PRIVATE_V4_RE.match(host):
			return False
		return all(0 <= int(part) <= 255 for part in host.split("."))
	return bool(_FQDN_RE.match(host))


def _private_v4_build_host(hostname: str) -> bool:
	"""A private IPv4 address a build server may sit on (10/8, 172.16/12,
	192.168/16) -- never loopback or link-local. Only with a fingerprint."""
	host = (hostname or "").strip()
	if not re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
		return False
	if not all(0 <= int(part) <= 255 for part in host.split(".")):
		return False
	return bool(_PRIVATE_V4_RE.match(host)) and not host.startswith(("127.", "169.254."))


async def async_ensure_local_access_token(hass: HomeAssistant) -> Optional[str]:
	"""Return an access token for the local HA REST API, minting one if needed.

	Reuses the component's own long-lived refresh token (created once for the
	owner user, named ``RELAY_TOKEN_CLIENT_NAME``) and derives a fresh access
	token from it on every (re)start — nothing secret is persisted by us.
	Returns ``None`` when there is no owner/admin user to mint for.
	"""
	user = await hass.auth.async_get_owner()
	if user is None:
		# Rare (e.g. owner deleted): fall back to the first active local admin.
		for candidate in await hass.auth.async_get_users():
			if candidate.is_active and candidate.is_admin and not candidate.system_generated:
				user = candidate
				break
	if user is None:
		_LOGGER.error("Relay: no owner/admin user found to mint a local access token for")
		return None
	refresh = next(
		(
			rt for rt in user.refresh_tokens.values()
			if rt.client_name == RELAY_TOKEN_CLIENT_NAME
			and rt.token_type == TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
		),
		None,
	)
	if refresh is None:
		refresh = await hass.auth.async_create_refresh_token(
			user,
			client_name=RELAY_TOKEN_CLIENT_NAME,
			token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
			access_token_expiration=_RELAY_TOKEN_LIFETIME,
		)
		_LOGGER.info("Relay: created the '%s' long-lived token for %s", RELAY_TOKEN_CLIENT_NAME, user.name)
	return hass.auth.async_create_access_token(refresh)


# The dashboard's /ws during a build: a full esp-idf compile pegs the add-on,
# and aiohttp closes a socket whose pong is more than half a heartbeat late.
# A minute keeps a busy dashboard's socket open; a dead one is still noticed.
ESPHOME_WS_HEARTBEAT = 60


def _core_call_timeout(asked: Any) -> float:
	"""How long to wait for Home Assistant on one relayed REST call.

	The portal sends the wait it is prepared to give (15 s, or up to 50 when
	a caller asks: ai_task.generate_data with an image takes 5–20 s). Never
	less than RELAY_RPC_TIMEOUT, as before, and never past the relay
	backend's own one-minute ceiling.
	"""
	if isinstance(asked, bool) or not isinstance(asked, (int, float)) or asked <= 0:
		return RELAY_RPC_TIMEOUT
	return min(max(RELAY_RPC_TIMEOUT, asked), RELAY_WS_MAX_REPLY_TIMEOUT)


def _too_large_to_relay(cmd_type: str) -> str:
	return (
		f"The answer to {cmd_type!r} is too large to relay (limit "
		f"{RELAY_WS_MAX_REPLY_BYTES // (1024 * 1024)} MB). Ask for less of it."
	)


def _ws_reply_timeout(command: dict) -> float:
	"""How long to wait for a command's reply.

	``supervisor/api`` carries its own ``timeout`` for Home Assistant to give
	the Supervisor (10 s unless told; the MCP asks 50 for an add-on stop or
	start). Waiting only RELAY_RPC_TIMEOUT here would give up on a call
	Home Assistant is still running, so wait that long plus a margin, up to
	the relay backend's own one-minute ceiling.
	"""
	asked = command.get("timeout")
	if isinstance(asked, bool) or not isinstance(asked, (int, float)) or asked <= 0:
		return RELAY_RPC_TIMEOUT
	return min(max(RELAY_RPC_TIMEOUT, asked + 5), RELAY_WS_MAX_REPLY_TIMEOUT)



# A relayed call's body is JSON, and the relay backend forwards only the
# fields it knows. Speech-to-text needs raw audio and one header, so its body
# arrives wrapped: {"$binary": {"base64", "content_type", "headers"}}, and
# only for POST /api/stt/<engine>. Nothing else may send bytes or headers.
BINARY_BODY_KEY = "$binary"
_BINARY_PATH_PREFIXES = ("/api/stt/",)
_BINARY_HEADERS = frozenset({"X-Speech-Content"})
_BINARY_TYPES = ("audio/", "application/octet-stream")
BINARY_BODY_MAX_BYTES = 2 * 1024 * 1024


def _binary_body(method: str, portion: str, body: Any):
	"""``(bytes, headers)`` for a wrapped binary body, ``None`` for an ordinary
	one, or a string saying why it is refused."""
	if not (isinstance(body, dict) and BINARY_BODY_KEY in body):
		return None
	if method != "POST" or not portion.startswith(_BINARY_PATH_PREFIXES):
		return "Refusing a binary body except to POST /api/stt/."
	wrapped = body.get(BINARY_BODY_KEY)
	if len(body) != 1 or not isinstance(wrapped, dict):
		return "A binary body must be the only thing in the request."
	content_type = str(wrapped.get("content_type") or "application/octet-stream")
	if not content_type.startswith(_BINARY_TYPES):
		return f"Refusing a binary body of type {content_type}."
	headers = {"Content-Type": content_type}
	for name, value in (wrapped.get("headers") or {}).items():
		if name not in _BINARY_HEADERS or not isinstance(value, str) or "\n" in value or "\r" in value:
			return f"Refusing the header {name!r} on a binary body."
		headers[name] = value
	try:
		data = base64.b64decode(str(wrapped.get("base64") or ""), validate=True)
	except (ValueError, TypeError):
		return "The binary body is not valid base64."
	if not data or len(data) > BINARY_BODY_MAX_BYTES:
		return f"A binary body must be between 1 byte and {BINARY_BODY_MAX_BYTES} bytes."
	return data, headers

class RelayClient:
	"""A single outbound relay connection for one Vome-linked HA instance."""

	def __init__(
		self,
		hass: Optional[HomeAssistant],
		*,
		server_id: str,
		secret: str,
		ws_url: Optional[str] = None,
		local_token: Optional[str] = None,
		local_url: Optional[str] = None,
		esphome_url: Optional[str] = None,
		forward_ui: bool = False,
		lan_routes: Optional[list] = None,
		webhooks: Optional[list] = None,
		session: Optional[aiohttp.ClientSession] = None,
		entry_id: Optional[str] = None,
	) -> None:
		self._hass = hass
		self._server_id = server_id
		# Which config entry this tunnel belongs to, so the "Remote access"
		# binary sensor and the Repairs issue can be told when it comes and
		# goes.  None in tests that build a bare client.
		self._entry_id = entry_id
		# When the socket last opened and last closed (time.time()), for the
		# sensor's attributes and for diagnostics.  None until it happens.
		self.connected_since: Optional[float] = None
		self.disconnected_since: Optional[float] = None
		# Vome refused this link's secret (401 on the upgrade, or 4001 on a
		# live socket): an ended trial, an unclaimed guest run, or a link
		# deleted on vome.io.  Not an outage, and not fixed by waiting.
		self.rejected = False
		self._secret = secret
		self._ws_url = ws_url or DEFAULT_RELAY_WS_URL
		self._local_token = local_token
		# Stored as an override only — the effective URL is resolved per use by
		# the ``local_url`` property so a port change is picked up without a
		# restart.  See resolve_local_core_url().
		self._local_url_override = (local_url or "").rstrip("/") or None
		self._esphome_url = (esphome_url or "").rstrip("/") or None
		# Full-UI forwarding is opt-in: it brokers the whole browser session, not
		# just the scoped /api surface, so the owner must enable it deliberately.
		self._forward_ui = bool(forward_ui)
		# Path→LAN tunnels (``/t/<slug>/…``).  Independent of forward_ui.
		self._lan_routes = normalise_routes(lan_routes)
		# Publicly callable webhook ids — also independent of forward_ui.
		self._webhooks = normalise_webhooks(webhooks)
		# Cache for the auto-discovered ESPHome dashboard base (Supervisor installs).
		self._esphome_base_cache: Optional[str] = None
		self._session = session
		self._task: Optional[asyncio.Task] = None
		self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
		self._closing = False
		# Live frontend-WebSocket bridges, keyed by the backend's socketId: the
		# local HA socket plus the task pumping its frames back up the tunnel.
		self._ws_local: dict[str, aiohttp.ClientWebSocketResponse] = {}
		# Frontend sockets whose first message (the auth) has not been seen;
		# see remote_auth_guard.
		self._ws_auth_pending: set[str] = set()
		# Loopback ports of end-to-end bridges, so their visitor is forgotten
		# when the bridge closes.
		self._e2e_ports: dict[str, int] = {}
		self._ws_pumps: dict[str, asyncio.Task] = {}
		# Same idea for raw-TCP LAN tunnels (e.g. RDP): a socketId maps to a
		# local (reader, writer) pair instead of a WebSocket, but rides the
		# same ws_open/ws_data/ws_close messages — see _handle_lan_ws_open.
		self._tcp_local: dict[str, tuple[asyncio.StreamReader, asyncio.StreamWriter]] = {}
		self._tcp_pumps: dict[str, asyncio.Task] = {}
		# Component-initiated requests awaiting a backend reply on this same
		# socket (the reverse direction of ha_rpc/http_proxy/ws_open, which are
		# all backend-initiated) — currently only mint_lan_tcp_token.
		self._pending_requests: dict[str, asyncio.Future] = {}
		# Reports Core's own failed logins up the relay (see login_watch.py).
		self._login_watcher: Optional[LoginWatcher] = None
		# Streaming forwards in flight, so an abort from the backend can find
		# the read it needs to stop: requestId -> _StreamSink.
		self._streaming: dict[Any, "_StreamSink"] = {}
		# Serialise writes to the single relay socket: HTTP responses and many
		# concurrent WS frames share it, and aiohttp does not guard interleaving.
		self._send_lock = asyncio.Lock()

	@property
	def connected(self) -> bool:
		"""Whether the tunnel to Vome is open right now."""
		return self._ws is not None and not self._ws.closed

	@property
	def server_id(self) -> str:
		return self._server_id

	@property
	def ws_url(self) -> str:
		return self._ws_url

	def _note_state(self, connected: bool, *, rejected: bool = False) -> None:
		"""Tell the rest of the integration the tunnel opened or closed.

		Both listeners are optional: a bare client (no hass, no entry) just
		keeps the timestamps.  The Repairs side is reached through a
		function so an import error there can never take the relay down.
		"""
		now = time.time()
		self.rejected = bool(rejected) and not connected
		if connected:
			self.connected_since = now
		elif not rejected or self.disconnected_since is None:
			# A refusal repeats every retry; the outage began at the first.
			self.disconnected_since = now
		if self._hass is None or not self._entry_id:
			return
		try:
			from homeassistant.helpers.dispatcher import async_dispatcher_send

			async_dispatcher_send(self._hass, SIGNAL_RELAY_STATE, self._entry_id, connected)
		except Exception as err:  # noqa: BLE001 - a listener's bug is not ours
			_LOGGER.debug("Relay (%s): state listeners failed: %s", self._server_id, err)
		try:
			from .relay_health import note_relay_state

			note_relay_state(self._hass, self._entry_id, connected, rejected=self.rejected)
		except Exception as err:  # noqa: BLE001
			_LOGGER.debug("Relay (%s): repairs hook failed: %s", self._server_id, err)

	@property
	def local_url(self) -> str:
		"""Base URL of this Home Assistant's own API, resolved on every use.

		Deliberately not cached: 2026.8 lets the listen port change under a
		running instance (and roll back again five minutes later), so anything
		captured at setup goes stale silently.
		"""
		return resolve_local_core_url(self._hass, self._local_url_override)

	def _get_session(self) -> aiohttp.ClientSession:
		if self._session is not None:
			return self._session
		return async_get_clientsession(self._hass)

	# ── Lifecycle ───────────────────────────────────────────────────────────

	def start(self) -> None:
		"""Start (or restart) the reconnecting relay loop."""
		if self._task is not None and not self._task.done():
			return
		self._closing = False
		self._task = self._hass.loop.create_task(self._run())
		# Core's own failed-login records go up the same socket, so the owner
		# can see attempts that never reached Vome's edge at all — a device on
		# their own network with a stale token, say.  See login_watch.py.
		if self._login_watcher is None:
			self._login_watcher = LoginWatcher(self._hass, self.send_access_events)
		self._login_watcher.start()

	async def stop(self) -> None:
		"""Stop the relay loop and close the socket."""
		self._closing = True
		if self._login_watcher is not None:
			self._login_watcher.stop()
		if self._ws is not None:
			with suppress(Exception):
				await self._ws.close()
		if self._task is not None:
			self._task.cancel()
			with suppress(asyncio.CancelledError):
				await self._task
			self._task = None

	async def _run(self) -> None:
		delay = RELAY_RECONNECT_DELAY
		while not self._closing:
			try:
				revoked = await self._connect_once()
				delay = RELAY_RECONNECT_DELAY  # a clean session resets backoff
				if revoked:
					delay = self._refused("closed the link (revoked)")
			except asyncio.CancelledError:
				raise
			except aiohttp.WSServerHandshakeError as err:
				if err.status in (401, 403):
					delay = self._refused(f"refused the link (HTTP {err.status})")
				else:
					_LOGGER.warning("Relay (%s) connection error: %s", self._server_id, err)
			except Exception as err:  # noqa: BLE001 - keep the loop alive
				_LOGGER.warning("Relay (%s) connection error: %s", self._server_id, err)
			if self._closing:
				break
			await asyncio.sleep(delay)
			delay = min(delay * 2, RELAY_RECONNECT_MAX_DELAY)

	def _refused(self, what: str) -> int:
		"""Vome said no to this secret: say so once, then retry slowly."""
		if not self.rejected:
			_LOGGER.warning(
				"Relay (%s): Vome %s. Link this home again from the Vome panel; "
				"retrying every %d minutes meanwhile",
				self._server_id, what, RELAY_REJECTED_RETRY_DELAY // 60,
			)
		self._note_state(False, rejected=True)
		return RELAY_REJECTED_RETRY_DELAY

	async def _connect_once(self) -> bool:
		"""One session.  True when Vome closed it as revoked."""
		session = self._get_session()
		headers = {"Authorization": f"Bearer {self._secret}"}
		async with session.ws_connect(self._ws_url, headers=headers, heartbeat=30) as ws:
			self._ws = ws
			_LOGGER.info("Relay connected to Vome (%s)", self._server_id)
			self._note_state(True)
			try:
				async for msg in ws:
					if msg.type == aiohttp.WSMsgType.TEXT:
						await self._handle_text(ws, msg.data)
					elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
						break
			finally:
				self._ws = None
				self._note_state(False)
				# A dropped tunnel orphans every bridged browser socket: tear
				# them down so a reconnect starts from a clean slate.
				await self._close_all_tunnels()
		_LOGGER.info("Relay disconnected from Vome (%s)", self._server_id)
		return ws.close_code == RELAY_CLOSE_REVOKED

	async def _send(self, ws: aiohttp.ClientWebSocketResponse, payload: dict) -> None:
		"""Serialise one JSON write to the shared relay socket."""
		async with self._send_lock:
			await ws.send_str(json.dumps(payload))

	# ── Message handling ────────────────────────────────────────────────────

	async def _handle_text(self, ws: aiohttp.ClientWebSocketResponse, raw: str) -> None:
		try:
			data = json.loads(raw)
		except (ValueError, TypeError):
			_LOGGER.debug("Relay (%s): ignoring non-JSON message", self._server_id)
			return
		mtype = data.get("type")
		if mtype == RELAY_WS_MSG_HA_RPC:
			await self._handle_rpc(ws, data)
		elif mtype == RELAY_WS_MSG_HTTP_PROXY:
			await self._handle_http_proxy(ws, data)
		elif mtype == RELAY_WS_MSG_WS_OPEN:
			await self._handle_ws_open(ws, data)
		elif mtype == RELAY_WS_MSG_WS_DATA:
			await self._handle_ws_data(data)
		elif mtype == RELAY_WS_MSG_WS_CLOSE:
			await self._handle_ws_close(data)
		elif mtype == RELAY_WS_MSG_PING:
			await self._send(ws, {"type": RELAY_WS_MSG_PONG})
		elif mtype == RELAY_WS_MSG_HTTP_PROXY_ABORT:
			# The browser stopped listening. Without this a closed tab leaves a
			# log tail being read forever, one open request per abandoned page.
			sink = self._streaming.get(data.get("requestId"))
			if sink is not None:
				sink.aborted = True
		elif mtype == RELAY_WS_MSG_HELLO:
			_LOGGER.debug("Relay (%s): hello acknowledged", self._server_id)
		elif mtype == RELAY_WS_MSG_MINT_LAN_TCP_TOKEN_RESPONSE:
			# Resolve with the whole payload so request_lan_tcp_token can surface
			# a backend-side error (bad slug, misconfig) instead of a blank token.
			self._resolve_pending_request(data.get("requestId"), data)

	def _resolve_pending_request(self, request_id: Any, value: Any) -> None:
		"""Resolve one of our own outgoing requests (see request_lan_tcp_token)."""
		future = self._pending_requests.pop(request_id, None)
		if future is not None and not future.done():
			future.set_result(value)

	async def _handle_rpc(self, ws: aiohttp.ClientWebSocketResponse, data: dict) -> None:
		request_id = data.get("requestId")
		try:
			status, body, error = await self.execute(
				data.get("method"), data.get("path"), data.get("body"), data.get("target"),
				expect=data.get("expect"), timeout=data.get("timeout"),
			)
		except asyncio.CancelledError:
			raise
		except Exception as err:  # noqa: BLE001 - one bad request, not one bad tunnel
			# Anything escaping here used to reach the reconnect loop, so a
			# single malformed or unsupported call dropped remote access for
			# everything sharing the tunnel. Fail the request instead.
			_LOGGER.exception(
				"Relay (%s) could not execute %s %s",
				self._server_id, data.get("method"), data.get("path"),
			)
			status, body, error = 0, None, f"Relay could not execute the request: {err}"
		response: dict[str, Any] = {
			"type": RELAY_WS_MSG_HA_RPC_RESPONSE,
			"requestId": request_id,
			"status": status,
		}
		if body is not None:
			response["body"] = body
		if error:
			response["error"] = error
		await self._send(ws, response)

	# ── Full-UI forwarding: arbitrary HTTP ──────────────────────────────────

	async def _handle_http_proxy(self, ws: aiohttp.ClientWebSocketResponse, data: dict) -> None:
		"""Proxy one whole browser HTTP request to the local HA and reply.

		Unlike ``ha_rpc`` this carries *any* path/method and the browser's own
		headers (cookies, auth) — Vome injects nothing.  The reply mirrors the
		local status, headers (hop-by-hop stripped, duplicates preserved) and
		body (base64) so binary assets survive the JSON hop.
		"""
		request_id = data.get("requestId")
		self._note_forward_host(data.get("headers"))
		# Only offer a sink when the backend said it can take a response in
		# pieces. An older backend does not send `stream`, and would be left
		# holding a head with no body it understands.
		sink = (
			_StreamSink(self, ws, request_id)
			if data.get("stream") and request_id is not None
			else None
		)
		if sink is not None:
			self._streaming[request_id] = sink
		try:
			status, headers, body_b64, error = await self._execute_http_proxy(
				data, sink=sink
			)
		finally:
			if sink is not None:
				self._streaming.pop(request_id, None)
		# A started stream has already sent its head and body; all that is left
		# is to close it off.
		if sink is not None and sink.started:
			await sink.finish(error)
			return
		response: dict[str, Any] = {
			"type": RELAY_WS_MSG_HTTP_PROXY_RESPONSE,
			"requestId": request_id,
			"status": status,
		}
		if headers is not None:
			response["headers"] = headers
		if body_b64 is not None:
			response["bodyB64"] = body_b64
		if error:
			response["error"] = error
		await self._send(ws, response)

	def _note_forward_host(self, headers: Any) -> None:
		"""Remember the friendly host this request came in on.

		Core has no way to learn the public name it is being served under — the
		relay reaches it over loopback — so the panel cannot offer to set
		``external_url`` without watching the traffic for it.  Best effort by
		design: a miss only costs the panel a pre-filled value.
		"""
		with suppress(Exception):  # noqa: BLE001 - never break a forward over a hint
			for name, value in _normalise_header_input(headers):
				if name.lower() != FORWARD_HOST_HEADER:
					continue
				host = value.strip()
				# Straight into a URL for the user, so refuse anything that
				# could carry a path, port trick or injected whitespace.
				if host and _SAFE_FORWARD_HOST_RE.fullmatch(host):
					self._hass.data.setdefault(DOMAIN, {})[FORWARD_HOST_KEY] = host
				return

	async def _execute_http_proxy(
		self, data: dict, *, sink: Optional["_StreamSink"] = None
	) -> tuple[int, Optional[list], Optional[str], Optional[str]]:
		"""Run one forwarded HTTP request; return ``(status, headers, bodyB64, error)``.

		``status`` is 0 on a local failure so the backend surfaces a 502.  Local
		redirects are returned verbatim (``allow_redirects=False``) so the browser
		follows them within the friendly domain.

		Paths under ``/t/<slug>/`` go to a configured LAN target (independent of
		``forward_ui``).  Everything else requires full-UI forwarding to local HA.
		"""
		method = str(data.get("method") or "GET").upper()
		path = data.get("path")
		if not isinstance(path, str) or not path.startswith("/"):
			return 0, None, None, "Refusing to proxy a non-absolute path."

		lan = parse_lan_path(path)
		if lan is not None:
			return await self._execute_lan_http_proxy(method, lan[0], lan[1], data)

		# Allowlisted webhooks are reachable without full-UI forwarding and
		# without a login — that is the whole point of a cloudhook. Nothing
		# else about the instance opens up: this matches one exact path per
		# explicitly listed id (see webhooks.py for why it is an allowlist).
		if is_forwardable_webhook(path, method, self._webhooks):
			return await self._proxy_http_to(
				method, self.local_url + path, data,
				error_timeout="Local Home Assistant timed out.",
				error_client="Local Home Assistant error",
			)

		if not self._forward_ui:
			return 0, None, None, "Full-UI forwarding is disabled for this Home Assistant."

		# Core sees every forwarded request as local, so it cannot keep a
		# "local network only" user local; we refuse them here instead.
		refusal = remote_auth_guard.refuse_request(
			self._hass, path, _normalise_header_input(data.get("headers")),
		)
		if refusal:
			return _json_refusal(refusal)
		if remote_auth_guard.is_token_path(path):
			# Never streamed: the tokens have to be read before they go out.
			status, headers, body_b64, error = await self._proxy_http_to(
				method, self.local_url + path, data,
				error_timeout="Local Home Assistant timed out.",
				error_client="Local Home Assistant error",
			)
			if status == 200 and body_b64 and await remote_auth_guard.refuse_token_response(
				self._hass, base64.b64decode(body_b64),
			):
				return _json_refusal(remote_auth_guard.REFUSAL, error="access_denied")
			return status, headers, body_b64, error
		return await self._proxy_http_to(
			method, self.local_url + path, data,
			error_timeout="Local Home Assistant timed out.",
			error_client="Local Home Assistant error",
			sink=sink,
		)

	async def _execute_lan_http_proxy(
		self,
		method: str,
		slug: str,
		remainder: str,
		data: dict,
	) -> tuple[int, Optional[list], Optional[str], Optional[str]]:
		"""Proxy one request to a configured LAN route under ``/t/<slug>/``."""
		route = find_route(self._lan_routes, slug)
		if route is None:
			return 0, None, None, f"No LAN route configured for '{slug}'."
		if route.get(ROUTE_SCHEME) == "tcp":
			return 0, None, None, (
				f"LAN route '{slug}' is TCP-only; open it as a tunnel, not HTTP."
			)
		base = route_base_url(route)
		if not base:
			return 0, None, None, f"LAN route '{slug}' has an invalid host/port."
		status, headers, body_b64, error = await self._proxy_http_to(
			method, base.rstrip("/") + remainder, data,
			error_timeout=f"LAN target '{slug}' timed out.",
			error_client=f"LAN target '{slug}' error",
		)
		if headers is not None:
			headers = rewrite_response_headers(headers, slug=slug, route=route)
		return status, headers, body_b64, error

	async def _proxy_http_to(
		self,
		method: str,
		url: str,
		data: dict,
		*,
		error_timeout: str,
		error_client: str,
		sink: Optional["_StreamSink"] = None,
	) -> tuple[int, Optional[list], Optional[str], Optional[str]]:
		"""Shared HTTP forward to ``url`` (local HA or a LAN device).

		With a ``sink``, a body still arriving when the read budget runs out is
		handed back in pieces rather than refused.  A LAN route passes no sink:
		its response headers are rewritten after this returns, which streaming
		would bypass.
		"""
		req_headers = {
			name: value for name, value in _normalise_header_input(data.get("headers"))
			if name.lower() not in RELAY_FORWARD_STRIP_HEADERS
		}
		body: Optional[bytes] = None
		raw_b64 = data.get("bodyB64")
		if raw_b64:
			try:
				body = base64.b64decode(raw_b64)
			except (ValueError, TypeError):
				return 0, None, None, "Malformed request body."
			if len(body) > RELAY_FORWARD_MAX_BODY:
				return 0, None, None, "Request body too large."
		session = self._get_session()
		try:
			async with session.request(
				method, url,
				headers=req_headers,
				data=body,
				allow_redirects=False,
				timeout=aiohttp.ClientTimeout(total=RELAY_FORWARD_HTTP_TIMEOUT),
			) as resp:
				raw, refusal = await _read_forwardable_body(resp, sink=sink)
				if sink is not None and sink.started:
					# Already delivered, head and body both.
					return resp.status, None, None, None
				if refusal is not None:
					return 0, None, None, refusal
				out_headers = _filter_forward_headers(resp.headers.items())
				return resp.status, out_headers, base64.b64encode(raw).decode("ascii"), None
		except asyncio.TimeoutError:
			return 0, None, None, error_timeout
		except aiohttp.ClientError as err:
			return 0, None, None, f"{error_client}: {err}"

	# ── Full-UI forwarding: frontend WebSocket bridge ───────────────────────

	async def _handle_ws_open(self, ws: aiohttp.ClientWebSocketResponse, data: dict) -> None:
		"""Open a local frontend WebSocket and bridge it to the browser."""
		socket_id = data.get("socketId")
		if not socket_id:
			return
		# An ESPHome build/log stream is its own target: it is not the frontend
		# socket and not a LAN route, and it must work regardless of whether
		# full-UI forwarding is enabled.
		if data.get("target") == RELAY_RPC_TARGET_ESPHOME:
			await self._handle_esphome_ws_open(ws, socket_id, data)
			return
		if data.get("target") == RELAY_RPC_TARGET_STATES:
			await self._handle_states_ws_open(ws, socket_id, data)
			return
		if data.get("target") in ("e2e", "e2e-acme"):
			# End-to-end access: still-encrypted bytes for this home's own TLS
			# server (or its ACME responder) — see e2e_remote.py.
			from .e2e_remote import port_for
			port = port_for(self._hass, data["target"]) if self._hass is not None else None
			if not port:
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
					"code": 1008, "reason": "End-to-end access is not on for this home.",
				})
				return
			await self._open_bridged_tcp(
				ws, socket_id, {ROUTE_HOST: "127.0.0.1", ROUTE_PORT: port}, data["target"],
			)
			# Tell the proxy which visitor this loopback connection carries:
			# its door limits and logs by the address Vome's router saw.
			tcp = self._tcp_local.get(socket_id)
			if tcp is not None and data["target"] == "e2e":
				from .e2e_remote import note_peer
				with suppress(Exception):
					local_port = tcp[1].get_extra_info("sockname")[1]
					note_peer(self._hass, local_port, data.get("peer"))
					self._e2e_ports[socket_id] = local_port
			return
		path = data.get("path") or "/api/websocket"
		lan = parse_lan_path(path)
		if lan is not None:
			await self._handle_lan_ws_open(ws, socket_id, lan[0], lan[1])
			return
		if not self._forward_ui:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": "Full-UI forwarding is disabled.",
			})
			return
		# Only the frontend's own socket, or an add-on's ingress WebSocket
		# (e.g. the ESPHome Device Builder dashboard), is bridgeable; refuse
		# anything else (exact match or the ingress shape, not a spoofable
		# prefix).
		portion = _safe_path_portion(str(path))
		if portion is None or (
			portion not in RELAY_FORWARD_WS_PATHS
			and not RELAY_FORWARD_WS_INGRESS_RE.match(portion)
		):
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": "WebSocket path not permitted.",
			})
			return
		if portion in RELAY_FORWARD_WS_PATHS:
			self._ws_auth_pending.add(socket_id)
		await self._open_bridged_ws(ws, socket_id, _to_ws_url(self.local_url, path))

	async def _handle_states_ws_open(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		data: dict,
	) -> None:
		"""Watch some entities' states and send each change up the relay.

		A dashboard showing a home's lights polled for their states every few
		seconds, each poll a brokered call counted against the key, and still saw
		a press land late. This sends a change the moment Home Assistant has it.

		The portal has already checked the key and names the entities; this end
		accepts nothing else. It reads states through Home Assistant's own state
		events in this process, so there is no command path here at all: a watch
		can only ever report states, never change them. First a ``snapshot`` of
		the entities as they are, then a ``state`` frame for each change (``null``
		state when one is removed).
		"""
		from homeassistant.core import Event, callback
		from homeassistant.helpers.event import async_track_state_change_event

		raw = data.get("entity_ids")
		pattern = re.compile(RELAY_STATES_ENTITY_RE)
		entity_ids = [e for e in raw if isinstance(e, str) and pattern.match(e)] if isinstance(raw, list) else []
		entity_ids = list(dict.fromkeys(entity_ids))[:RELAY_STATES_MAX_ENTITIES]
		watches: set = self.__dict__.setdefault("_state_watches", set())
		if not entity_ids or len(watches) >= RELAY_STATES_MAX_WATCHES:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id, "code": 1008,
				"reason": "No entities to watch." if not entity_ids else "Too many watches on this home.",
			})
			return

		def frame(entity_id: str, state) -> dict:
			if state is None:
				return {"entity_id": entity_id, "state": None}
			return {
				"entity_id": entity_id,
				"state": state.state,
				"attributes": dict(state.attributes),
				"last_changed": state.last_changed.isoformat(),
			}

		queue: asyncio.Queue = asyncio.Queue(maxsize=1000)

		@callback
		def changed(event: Event) -> None:
			data = event.data
			with suppress(asyncio.QueueFull):
				queue.put_nowait(frame(data.get("entity_id"), data.get("new_state")))

		unsubscribe = async_track_state_change_event(self._hass, entity_ids, changed)
		await self._send(ws, {"type": RELAY_WS_MSG_WS_OPEN_ACK, "socketId": socket_id})
		snapshot = [frame(e, self._hass.states.get(e)) for e in entity_ids]
		await self._send(ws, {
			"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id,
			"text": json.dumps({"event": "snapshot", "states": snapshot}, default=str),
		})

		async def pump() -> None:
			try:
				while True:
					one = await queue.get()
					# Changes that arrive together go up together.
					batch = [one]
					while not queue.empty() and len(batch) < 100:
						batch.append(queue.get_nowait())
					await self._send(ws, {
						"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id,
						"text": json.dumps({"event": "states", "states": batch}, default=str),
					})
			finally:
				unsubscribe()
				watches.discard(socket_id)

		# Torn down like any bridge: the backend's ws_close, or the relay dropping.
		watches.add(socket_id)
		self._ws_pumps[socket_id] = asyncio.ensure_future(pump())
		_LOGGER.debug("Relay (%s): watching %d entities", self._server_id, len(entity_ids))

	async def _handle_lan_ws_open(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		slug: str,
		remainder: str,
	) -> None:
		"""Open a WebSocket (or, for a ``tcp`` route, a raw TCP socket) to a
		configured LAN route under ``/t/<slug>/``."""
		route = find_route(self._lan_routes, slug)
		if route is None:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": f"No LAN route configured for '{slug}'.",
			})
			return
		if route.get(ROUTE_SCHEME) == "tcp":
			await self._open_bridged_tcp(ws, socket_id, route, slug)
			return
		if not route_allows_websocket(route):
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": f"LAN WebSocket not permitted for '{slug}'.",
			})
			return
		base = route_base_url(route)
		if not base:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": f"LAN route '{slug}' is invalid.",
			})
			return
		await self._open_bridged_ws(ws, socket_id, _to_ws_url(base, remainder))

	async def _handle_esphome_ws_open(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		data: dict,
	) -> None:
		"""Run one ESPHome build/log command and stream its output up the relay.

		This is what lets a remote agent flash a device and read its logs with no
		inbound exposure and without touching the dashboard directly. It matters
		more than it looks: the add-on is host-networked with its web port
		disabled, behind an ingress nginx admitting only the Supervisor and
		127.0.0.1, so on a default install the component is the *only* thing that
		can reach the dashboard at all.

		The command and configuration are validated here and the request is
		composed locally, so nothing the caller sends is forwarded verbatim to a
		dashboard that has no authentication of its own. Output is translated to
		the line/exit frames the relay already carries (see esphome_ws), so the
		backend, portal and MCP never learn that ESPHome changed its API.
		"""
		command = str(data.get("command") or "")
		if command not in ESPHOME_STREAM_COMMANDS:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": f"Unsupported ESPHome command: {command!r}.",
			})
			return
		configuration = str(data.get("configuration") or "")
		if not ESPHOME_CONFIG_RE.match(configuration):
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1008, "reason": "Invalid ESPHome configuration filename.",
			})
			return
		base, problem = await self._resolve_esphome_base()
		if not base:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1011, "reason": problem or "ESPHome dashboard not found.",
			})
			return

		port = data.get("port")
		port = port if isinstance(port, str) and port else None
		try:
			local = await self._get_session().ws_connect(
				_to_ws_url(base, WS_PATH), heartbeat=ESPHOME_WS_HEARTBEAT
			)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			# A cached address may be stale (add-on restarted since discovery),
			# so drop it and let the next call re-discover.
			self._esphome_base_cache = None
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1011, "reason": f"ESPHome dashboard error: {err}",
			})
			return

		self._ws_local[socket_id] = local
		await self._send(ws, {"type": RELAY_WS_MSG_WS_OPEN_ACK, "socketId": socket_id})
		_LOGGER.debug(
			"Relay (%s): ESPHome %s %s", self._server_id, command, configuration
		)
		self._ws_pumps[socket_id] = asyncio.ensure_future(
			self._pump_esphome(ws, socket_id, local, command, configuration, port)
		)

	async def _pump_esphome(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		local: aiohttp.ClientWebSocketResponse,
		command: str,
		configuration: str,
		port: Optional[str],
	) -> None:
		"""Drive one ESPHome command, forwarding translated frames upward."""
		close_code, close_reason = 1000, ""

		async def emit(frame: dict) -> None:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_DATA,
				"socketId": socket_id,
				"text": json.dumps(frame),
			})

		async def reconnect() -> EsphomeWsSession:
			# The job survives its socket; a fresh one follows it again.
			nonlocal local
			with suppress(Exception):
				await local.close()
			base, problem = await self._resolve_esphome_base()
			if not base:
				raise EsphomeWsError(problem or "ESPHome dashboard not found.")
			local = await self._get_session().ws_connect(
				_to_ws_url(base, WS_PATH), heartbeat=ESPHOME_WS_HEARTBEAT
			)
			self._ws_local[socket_id] = local
			fresh = EsphomeWsSession(local)
			await fresh.handshake(RELAY_RPC_TIMEOUT)
			return fresh

		try:
			session = EsphomeWsSession(local)
			await session.handshake(RELAY_RPC_TIMEOUT)
			await session.run_build_command(
				command, configuration, port, emit, ESPHOME_STREAM_TIMEOUT,
				reconnect=reconnect,
			)
		except EsphomeWsError as err:
			close_code, close_reason = 1011, str(err)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			close_code, close_reason = 1011, f"ESPHome dashboard error: {err}"
		except asyncio.CancelledError:
			close_code, close_reason = 1000, "cancelled"
		finally:
			self._ws_local.pop(socket_id, None)
			self._ws_pumps.pop(socket_id, None)
			with suppress(Exception):
				await local.close()
			with suppress(Exception):
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
					"code": close_code, "reason": close_reason,
				})

	async def _open_bridged_ws(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		local_url: str,
		initial: Optional[dict] = None,
	) -> None:
		"""Connect to ``local_url`` and register the pump for this bridge.

		``initial`` is a frame sent as soon as the socket opens — the ESPHome
		``spawn`` command, which the component composes itself rather than
		relaying (see :meth:`_handle_esphome_ws_open`).
		"""
		try:
			local = await self._get_session().ws_connect(local_url, heartbeat=30)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			# A cached dashboard address may be stale (add-on restarted since
			# discovery), so drop it and let the next call re-discover.
			self._esphome_base_cache = None
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1011, "reason": f"Local WebSocket error: {err}",
			})
			return
		if initial is not None:
			try:
				await local.send_json(initial)
			except (aiohttp.ClientError, asyncio.TimeoutError) as err:
				with suppress(Exception):
					await local.close()
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
					"code": 1011, "reason": f"Local WebSocket error: {err}",
				})
				return
		self._ws_local[socket_id] = local
		await self._send(ws, {"type": RELAY_WS_MSG_WS_OPEN_ACK, "socketId": socket_id})
		self._ws_pumps[socket_id] = asyncio.ensure_future(
			self._pump_local_ws(ws, socket_id, local)
		)

	async def _pump_local_ws(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		local: aiohttp.ClientWebSocketResponse,
	) -> None:
		"""Forward frames from the local HA socket up to the browser, until closed."""
		close_code, close_reason = 1000, ""
		try:
			async for msg in local:
				if msg.type == aiohttp.WSMsgType.TEXT:
					await self._send(ws, {
						"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id, "text": msg.data,
					})
				elif msg.type == aiohttp.WSMsgType.BINARY:
					await self._send(ws, {
						"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id,
						"dataB64": base64.b64encode(msg.data).decode("ascii"),
					})
				elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
					break
		except (aiohttp.ClientError, asyncio.CancelledError):
			pass
		finally:
			self._ws_local.pop(socket_id, None)
			self._ws_pumps.pop(socket_id, None)
			with suppress(Exception):
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
					"code": close_code, "reason": close_reason,
				})

	async def _open_bridged_tcp(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		route: dict,
		slug: str,
	) -> None:
		"""Open a raw TCP connection to ``route`` and register the pump for it.

		Reuses ws_open_ack/ws_data/ws_close unchanged: the other end (backend +
		CLI tunnel client) doesn't know or care that this bridge's local side is
		a TCP socket rather than a WebSocket.
		"""
		host = str(route.get(ROUTE_HOST) or "")
		try:
			port = int(route.get(ROUTE_PORT) or 0)
		except (TypeError, ValueError):
			port = 0
		if not host or port < 1 or port > 65535:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1011, "reason": f"LAN route '{slug}' has an invalid host/port.",
			})
			return
		try:
			reader, writer = await asyncio.open_connection(host, port)
		except (OSError, asyncio.TimeoutError) as err:
			await self._send(ws, {
				"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
				"code": 1011, "reason": f"LAN target '{slug}' connect failed: {err}",
			})
			return
		self._tcp_local[socket_id] = (reader, writer)
		await self._send(ws, {"type": RELAY_WS_MSG_WS_OPEN_ACK, "socketId": socket_id})
		self._tcp_pumps[socket_id] = asyncio.ensure_future(
			self._pump_local_tcp(ws, socket_id, reader)
		)

	async def _pump_local_tcp(
		self,
		ws: aiohttp.ClientWebSocketResponse,
		socket_id: str,
		reader: asyncio.StreamReader,
	) -> None:
		"""Forward bytes from the local TCP socket up to the tunnel, until closed."""
		close_code, close_reason = 1000, ""
		try:
			while True:
				chunk = await reader.read(65536)
				if not chunk:
					break
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id,
					"dataB64": base64.b64encode(chunk).decode("ascii"),
				})
		except (OSError, asyncio.CancelledError):
			pass
		finally:
			tcp = self._tcp_local.pop(socket_id, None)
			self._tcp_pumps.pop(socket_id, None)
			e2e_port = self._e2e_ports.pop(socket_id, None)
			if e2e_port is not None and self._hass is not None:
				from .e2e_remote import forget_peer
				forget_peer(self._hass, e2e_port)
			if tcp is not None:
				with suppress(Exception):
					tcp[1].close()
			with suppress(Exception):
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_CLOSE, "socketId": socket_id,
					"code": close_code, "reason": close_reason,
				})

	async def request_lan_tcp_token(
		self, slug: str, ttl_seconds: int = LAN_TCP_TOKEN_DEFAULT_TTL
	) -> tuple[Optional[str], Optional[str]]:
		"""Ask the backend to mint a short-lived bearer token for a ``tcp`` LAN
		route, over the already-authenticated relay socket.

		Returns ``(token, None)`` or ``(None, error)``.  Called from the
		``mint_lan_tcp_token`` service (see services_remote.py) so a CLI tunnel
		client (e.g. ``npx home-assistant-mcp tunnel``) never needs its own
		credential — the token is scoped server-side to this server_id + slug.
		"""
		ws = self._ws
		if ws is None:
			return None, "Relay is not connected."
		request_id = str(uuid.uuid4())
		future: asyncio.Future = self._hass.loop.create_future()
		self._pending_requests[request_id] = future
		await self._send(ws, {
			"type": RELAY_WS_MSG_MINT_LAN_TCP_TOKEN,
			"requestId": request_id,
			"slug": slug,
			"ttlSeconds": ttl_seconds,
		})
		try:
			result = await asyncio.wait_for(future, timeout=RELAY_MINT_TOKEN_TIMEOUT)
		except asyncio.TimeoutError:
			self._pending_requests.pop(request_id, None)
			return None, "Timed out waiting for a tunnel token from Vome."
		if isinstance(result, dict):
			if result.get("error"):
				return None, str(result["error"])
			token = result.get("token")
		else:
			token = result  # legacy backends resolved with the bare token
		if not token:
			return None, "Vome did not return a tunnel token."
		return str(token), None

	async def send_access_events(self, events: list) -> bool:
		"""Report this home's own access events to Vome.

		Returns whether the batch actually went out.  Nothing waits on a
		reply -- there is none -- but the return value lets a caller that
		must not lose these silently (see ``login_watch.LoginWatcher``) know
		to hold onto them and try again once the relay is back, rather than
		believe a login failure was reported when the relay was simply down.
		"""
		ws = self._ws
		if ws is None or not events:
			return False
		try:
			await self._send(ws, {
				"type": RELAY_WS_MSG_ACCESS_EVENTS,
				"events": list(events)[:ACCESS_EVENTS_MAX_BATCH],
			})
		except Exception:  # noqa: BLE001 - reported as a failed send, not raised
			return False
		return True

	async def _handle_ws_data(self, data: dict) -> None:
		"""Forward one frame down to the local HA socket or TCP connection."""
		socket_id = data.get("socketId")
		local = self._ws_local.get(socket_id)
		if local is not None and socket_id in self._ws_auth_pending and data.get("text") is not None:
			refusal = remote_auth_guard.refuse_ws_auth(self._hass, data["text"])
			if refusal:
				await self._refuse_ws_auth(socket_id, refusal)
				return
			with suppress(ValueError, TypeError, AttributeError):
				if json.loads(data["text"]).get("type") == "auth":
					self._ws_auth_pending.discard(socket_id)
		if local is not None:
			try:
				if data.get("dataB64") is not None:
					await local.send_bytes(base64.b64decode(data["dataB64"]))
				elif data.get("text") is not None:
					await local.send_str(str(data["text"]))
			except (aiohttp.ClientError, ValueError, TypeError) as err:
				_LOGGER.debug("Relay (%s) ws_data forward failed: %s", self._server_id, err)
			return
		tcp = self._tcp_local.get(socket_id)
		if tcp is not None and data.get("dataB64") is not None:
			_, writer = tcp
			try:
				writer.write(base64.b64decode(data["dataB64"]))
				await writer.drain()
			except (OSError, ValueError, TypeError) as err:
				_LOGGER.debug("Relay (%s) tcp_data forward failed: %s", self._server_id, err)

	async def _refuse_ws_auth(self, socket_id: str, reason: str) -> None:
		"""Answer the browser as core would, then close the bridge."""
		ws = self._ws
		if ws is not None:
			with suppress(Exception):
				await self._send(ws, {
					"type": RELAY_WS_MSG_WS_DATA, "socketId": socket_id,
					"text": json.dumps({"type": "auth_invalid", "message": reason}),
				})
		await self._teardown_tunnel(socket_id)

	async def _handle_ws_close(self, data: dict) -> None:
		"""Close a bridged socket because the browser side went away."""
		await self._teardown_tunnel(data.get("socketId"))

	async def _teardown_tunnel(self, socket_id: Optional[str]) -> None:
		"""Cancel the pump and close the local socket (WebSocket or TCP) for one bridge."""
		if not socket_id:
			return
		self._ws_auth_pending.discard(socket_id)
		e2e_port = self._e2e_ports.pop(socket_id, None)
		if e2e_port is not None and self._hass is not None:
			from .e2e_remote import forget_peer
			forget_peer(self._hass, e2e_port)
		pump = self._ws_pumps.pop(socket_id, None) or self._tcp_pumps.pop(socket_id, None)
		if pump is not None:
			pump.cancel()
			with suppress(asyncio.CancelledError):
				await pump
		local = self._ws_local.pop(socket_id, None)
		if local is not None:
			with suppress(Exception):
				await local.close()
		tcp = self._tcp_local.pop(socket_id, None)
		if tcp is not None:
			with suppress(Exception):
				tcp[1].close()

	async def _close_all_tunnels(self) -> None:
		"""Tear down every bridged socket (called when the relay drops)."""
		socket_ids = set(self._ws_local) | set(self._ws_pumps) | set(self._tcp_local) | set(self._tcp_pumps)
		for socket_id in socket_ids:
			await self._teardown_tunnel(socket_id)

	# ── Local Home Assistant execution ──────────────────────────────────────

	def _resolve_local(self) -> tuple[Optional[str], Optional[str]]:
		"""Return ``(base_url, token)`` for the local core API, or ``(None, None)``.

		``local_token`` is either the user's manual long-lived token (the
		"alternative connection" options) or the one async_start_relay minted
		via ``hass.auth``.  The Supervisor ``/core/api`` proxy is deliberately
		not used: it 401s requests authenticated with core's own token.
		"""
		if self._local_token:
			return self.local_url, self._local_token
		return None, None

	async def execute(
		self,
		method: Optional[str],
		path: Optional[str],
		body: Any,
		target: Optional[str] = None,
		*,
		expect: Optional[str] = None,
		timeout: Any = None,
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Execute one relayed call locally; return ``(status, body_text, error)``.

		``target`` selects the local service: the HA core REST API (``core``, the
		default), the ESPHome dashboard (``esphome``), a file under the config
		directory (``files``), or one allowlisted HA WebSocket command
		(``websocket``).  ``status`` is 0 on a local failure.

		``expect="base64"`` (core only) is for a body that is not text — a
		camera still: see :meth:`_execute_core`.
		"""
		if target == RELAY_RPC_TARGET_ESPHOME:
			return await self._execute_esphome(method, path, body)
		if target == RELAY_RPC_TARGET_FILES:
			return await self._execute_files(method, path, body)
		if target == RELAY_RPC_TARGET_WEBSOCKET:
			return await self._execute_websocket(body)
		return await self._execute_core(method, path, body, expect=expect, timeout=timeout)

	def _config_dir(self) -> Optional[Path]:
		"""Home Assistant's config directory, resolved."""
		if self._hass is None:
			return None
		try:
			return Path(self._hass.config.path()).resolve()
		except Exception:  # pragma: no cover - defensive
			return None

	def _resolve_config_path(self, raw: Any) -> tuple[Optional[Path], Optional[str]]:
		"""Resolve ``raw`` inside the config directory, or explain the refusal."""
		base = self._config_dir()
		if base is None:
			return None, "Home Assistant config directory is not available."
		return self._resolve_under(
			base, raw, "the Home Assistant config directory", FILES_DENIED_DIRS
		)

	def _media_dir(self) -> tuple[Optional[Path], Optional[str]]:
		"""Home Assistant's own media folder, resolved, or why there is none.

		Home Assistant decides where that is (``hass.config.media_dirs``):
		``/media`` in a container, which is every HAOS and Supervised install,
		otherwise ``<config>/media``, unless ``media_dirs:`` in the YAML names
		others. ``local`` is the one its Media panel shows as "My media".
		"""
		if self._hass is None:
			return None, "Home Assistant is not available."
		dirs = getattr(self._hass.config, "media_dirs", None)
		raw = None
		if isinstance(dirs, dict) and dirs:
			raw = dirs.get("local") or next(iter(dirs.values()))
		if not raw:
			try:
				raw = self._hass.config.path("media")
			except Exception:  # pragma: no cover - defensive
				raw = None
		if not raw:
			return None, "Home Assistant has no media folder."
		try:
			base = Path(raw).resolve()
		except (OSError, ValueError) as err:
			return None, f"Home Assistant's media folder is not available: {err}"
		if not base.is_dir():
			return None, f"Home Assistant has no media folder ({raw} does not exist)."
		return base, None

	def _named_media_dirs(self, base: Optional[Path]) -> dict[str, Path]:
		"""The other folders ``media_dirs:`` names, keyed as Home Assistant keys them.

		Home Assistant shows each as its own media source next to "My media"
		(GamlaBio's ``frontpath: /config/frontpath_snapshots``), so a caller
		naturally asks for ``frontpath/<file>``. The main folder is excluded,
		and so is any entry that does not exist on disk.
		"""
		dirs = getattr(getattr(self._hass, "config", None), "media_dirs", None)
		if not isinstance(dirs, dict):
			return {}
		named: dict[str, Path] = {}
		for key, raw in dirs.items():
			if not isinstance(key, str) or not key or "/" in key or not raw:
				continue
			try:
				folder = Path(raw).resolve()
			except (OSError, ValueError):
				continue
			if folder == base or not folder.is_dir():
				continue
			named[key] = folder
		return named

	def _media_target(
		self, rel: str
	) -> tuple[Optional[Path], Optional[Path], str, Optional[str]]:
		"""``(base, target, prefix, problem)`` for one media path.

		A path whose first segment names a ``media_dirs`` folder is served from
		that folder, unless the main media folder has a real subfolder of the
		same name, which keeps every path that worked before working the same.
		``prefix`` is that segment, put back on every path in the answer so a
		listing's paths can be read straight back.
		"""
		base, problem = self._media_dir()
		named = self._named_media_dirs(base)
		clean = (rel or "").strip().lstrip("/")
		head, _, rest = clean.partition("/")
		if head in named and not (base is not None and (base / head).is_dir()):
			folder = named[head]
			target, problem = self._resolve_under(folder, rest, f"the {head} media folder")
			return folder, target, head, problem
		if base is None:
			return None, None, "", problem
		target, problem = self._resolve_under(base, clean, "the Home Assistant media folder")
		return base, target, "", problem

	@staticmethod
	def _resolve_under(
		base: Path, raw: Any, where: str, denied: tuple[str, ...] = ()
	) -> tuple[Optional[Path], Optional[str]]:
		"""Resolve ``raw`` inside ``base``, or explain the refusal (see file_ops)."""
		return file_ops.resolve_under(base, raw, where, denied)

	async def _execute_files(
		self, method: Optional[str], path: Optional[str], body: Any
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Serve one file call under the config directory, or the media folder.

		The whole point of this target: a hosted home has no SSH and no host
		shell, so a file with no UI equivalent could only be edited through a
		browser add-on. Every call is confined to its directory and gated on
		``ha:files`` upstream. YAML is read here but changed only by the Vome
		app (see app_channel), because an integration must not write it.
		"""
		portion = _safe_path_portion(path)
		if portion is None or portion not in FILES_ALLOWED_PATHS:
			return 0, None, "Refusing a non-allowlisted file operation."
		method = (method or "GET").upper()
		if method not in FILES_ALLOWED_METHODS:
			return 0, None, f"Unsupported file method: {method}"
		if portion in FILES_POST_ONLY_PATHS and method != "POST":
			return 0, None, f"{portion[1:].capitalize()} must be a POST."
		if portion in FILES_MEDIA_PATHS and method != "GET":
			return 0, None, "The media folder is read-only here; use GET."

		query: dict[str, str] = {}
		if "?" in (path or ""):
			for part in path.split("?", 1)[1].split("&"):
				key, _, value = part.partition("=")
				query[key] = unquote(value)

		try:
			# Resolving a path stats the disk, so it runs in the executor
			# with the operation itself, never on the event loop.
			result = await self._hass.async_add_executor_job(
				self._files_job, portion, query, body,
			)
		except Exception as err:  # pragma: no cover - defensive
			_LOGGER.debug("Relay (%s) file op failed: %s", self._server_id, err)
			return 0, None, f"File operation failed: {err}"
		if isinstance(result, dict):
			return await self._hand_yaml_to_app(result)
		return result

	def _files_job(
		self, portion: str, query: dict[str, str], body: Any
	) -> Any:
		"""Blocking half of :meth:`_execute_files`, run in an executor.

		Returns the ``(status, body, error)`` answer, or, for a change to a
		YAML file, the request to hand to the Vome app instead.
		"""
		rel = query.get("path", "")
		read_encoding = query.get("encoding", "utf8")
		if portion in FILES_MEDIA_PATHS:
			base, target, prefix, problem = self._media_target(rel)
			if base is None or target is None:
				return 0, None, problem
			extra = (
				sorted(self._named_media_dirs(base))
				if portion == "/media_list" and not prefix and target == base else []
			)
			return self._media_op(
				portion, base, target, read_encoding, prefix, extra, query,
			)

		base = self._config_dir()
		target, problem = self._resolve_config_path(rel)
		if target is None:
			return 0, None, problem
		if portion == "/move":
			to = query.get("to", "")
			if not to.strip().lstrip("/"):
				return 0, None, "Move needs a destination: ?to=<path>."
			dest, problem = self._resolve_config_path(to)
			if dest is None:
				return 0, None, problem
			overwrite = query.get("overwrite", "0").strip().lower() in ("1", "true")
			if file_ops.is_yaml(target) or file_ops.is_yaml(dest):
				return {
					"op": "move", "path": str(target.relative_to(base)),
					"to": str(dest.relative_to(base)), "overwrite": overwrite,
				}
			return self._move_file(target, dest, overwrite)
		if portion in ("/write", "/delete") and file_ops.is_yaml(target):
			return {
				"op": portion[1:],
				"path": str(target.relative_to(base)),
				"body": body if portion == "/write" else None,
			}
		return self._files_op(portion, target, body, read_encoding, query)

	async def _hand_yaml_to_app(
		self, request: dict
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Have the Vome app make a YAML change, or say why it cannot be made."""
		answer, problem = await app_channel.async_request(self._hass, "/files", request)
		if answer is None:
			return 0, None, problem
		return 200, json.dumps(answer.get("result") or {}), None

	@staticmethod
	def _list_dir(
		base: Path, target: Path, denied: tuple[str, ...] = (),
		query: Optional[dict[str, str]] = None,
	) -> tuple[int, Optional[str], Optional[str]]:
		"""One directory's entries, filtered, sorted and paged (see file_ops.list_dir)."""
		return file_ops.list_dir(base, target, denied, query)

	@staticmethod
	def _read_file(
		base: Path, target: Path, read_encoding: str, limit: int, too_big: str
	) -> tuple[int, Optional[str], Optional[str]]:
		"""One file's content as UTF-8 text or base64, refused above ``limit``."""
		if not target.is_file():
			return 0, None, "Not a file, or it does not exist."
		size = target.stat().st_size
		if size > limit:
			return 0, None, f"File is {size} bytes; the limit is {limit}. {too_big}"
		if read_encoding == "base64":
			try:
				data = target.read_bytes()
			except OSError as err:
				return 0, None, f"Could not read the file: {err}"
			return 200, json.dumps({
				"path": str(target.relative_to(base)),
				"content": base64.b64encode(data).decode("ascii"),
				"encoding": "base64",
			}), None
		try:
			text = target.read_text(encoding="utf-8")
		except (UnicodeDecodeError, ValueError):
			return 0, None, (
				"File is not UTF-8 text. Pass ?encoding=base64 to read it as binary."
			)
		except OSError as err:
			return 0, None, f"Could not read the file: {err}"
		return 200, json.dumps({
			"path": str(target.relative_to(base)), "content": text, "encoding": "utf8"
		}), None

	def _media_op(
		self, portion: str, base: Path, target: Path, read_encoding: str = "utf8",
		prefix: str = "", extra_dirs: Optional[list] = None,
		query: Optional[dict[str, str]] = None,
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Blocking half of a media-folder call: list or read, never write.

		``prefix`` names the ``media_dirs`` folder the call was served from and
		goes back on every path in the answer; ``extra_dirs`` are those folders,
		shown as entries of the root listing so a caller can find them.
		"""
		if portion == "/media_list":
			status, body, error = self._list_dir(base, target, (), query)
		else:
			status, body, error = self._read_file(
				base, target, read_encoding, FILES_MAX_MEDIA_READ_BYTES,
				"A media file crosses the relay as one message, so larger ones "
				"cannot be fetched this way.",
			)
		if status != 200 or body is None or not (prefix or extra_dirs):
			return status, body, error
		payload = json.loads(body)

		def _prefixed(value: str) -> str:
			return f"{prefix}/{value}" if value else prefix

		if prefix:
			payload["path"] = _prefixed(payload.get("path") or "")
			for entry in payload.get("entries") or []:
				entry["path"] = _prefixed(entry.get("path") or "")
		entries = payload.get("entries")
		# The named folders lead the root listing's first page, unfiltered
		# listings only: a caller paging or matching a pattern is after files.
		filtered = bool((query or {}).get("glob")) or (query or {}).get("offset") not in (None, "", "0")
		if extra_dirs and isinstance(entries, list) and not filtered:
			taken = {entry.get("name") for entry in entries}
			added = [
				{"name": key, "path": key, "is_dir": True, "size": None, "media_dir": True}
				for key in extra_dirs if key not in taken
			]
			entries[:0] = added
			if isinstance(payload.get("total_entries"), int):
				payload["total_entries"] += len(added)
		return status, json.dumps(payload), error

	def _move_file(
		self, source: Path, dest: Path, overwrite: bool
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Blocking half of ``/move`` for a file that is not YAML (see file_ops)."""
		return file_ops.move_file(self._config_dir(), source, dest, overwrite)

	def _files_op(
		self, portion: str, target: Path, body: Any, read_encoding: str = "utf8",
		query: Optional[dict[str, str]] = None,
	) -> tuple[int, Optional[str], Optional[str]]:
		"""List, read, write or delete under the config directory (not YAML changes)."""
		base = self._config_dir()
		if portion == "/list":
			return self._list_dir(base, target, FILES_DENIED_DIRS, query)

		if portion == "/read":
			return self._read_file(
				base, target, read_encoding, FILES_MAX_READ_BYTES,
				"This target is for configuration files and small packaged "
				"assets, not a media library.",
			)

		if portion == "/delete":
			return file_ops.delete_file(base, target)
		return file_ops.write_file(base, target, body)

	async def _execute_websocket(
		self, command: Any
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Run one HA WebSocket command (portal validates scope before dispatch)."""
		if not isinstance(command, dict):
			return 0, None, "WebSocket command must be a JSON object."
		cmd_type = command.get("type")
		if not isinstance(cmd_type, str) or not WS_COMMAND_TYPE_RE.match(cmd_type):
			return 0, None, "Refusing to execute a malformed WebSocket command."
		if cmd_type.startswith(WS_COMMAND_DENIED_PREFIXES):
			return 0, None, (
				f"Refusing {cmd_type!r}: it would issue a Home Assistant credential "
				"that works without Vome."
			)
		try:
			raw = json.dumps(command)
		except (TypeError, ValueError):
			return 0, None, "WebSocket command must be JSON-serialisable."
		if len(raw) > RELAY_WS_MAX_COMMAND_BYTES:
			return 0, None, "WebSocket command too large."
		base, token = self._resolve_local()
		if not token:
			return 0, None, (
				"No local access token available; the component could not mint "
				"one (no owner user?) and none is configured in the relay options."
			)
		ws_url = _to_ws_url(base, "/api/websocket")
		session = self._get_session()
		payload = {k: v for k, v in command.items() if k != "id"}
		payload["id"] = 1
		reply_timeout = _ws_reply_timeout(command)
		try:
			async with session.ws_connect(
				ws_url, heartbeat=30, timeout=aiohttp.ClientTimeout(total=RELAY_RPC_TIMEOUT),
				max_msg_size=RELAY_WS_MAX_REPLY_BYTES,
			) as ws:
				msg = await ws.receive_json(timeout=RELAY_RPC_TIMEOUT)
				if msg.get("type") != "auth_required":
					return 0, None, f"Unexpected WebSocket greeting: {msg.get('type')}"
				await ws.send_json({"type": "auth", "access_token": token})
				while True:
					auth_msg = await ws.receive_json(timeout=RELAY_RPC_TIMEOUT)
					if auth_msg.get("type") == "auth_ok":
						break
					if auth_msg.get("type") == "auth_invalid":
						return 0, None, "Local Home Assistant rejected the access token."
				await ws.send_json(payload)
				while True:
					result = await ws.receive_json(timeout=reply_timeout)
					if result.get("type") == "result" and result.get("id") == 1:
						if result.get("success"):
							answer = json.dumps(result.get("result"))
							if (
								len(answer) > RELAY_WS_MAX_ESCAPED_BYTES // 4
								and len(json.dumps(answer)) > RELAY_WS_MAX_ESCAPED_BYTES
							):
								return 0, None, _too_large_to_relay(cmd_type)
							return 200, answer, None
						err = result.get("error") or {}
						code = _ws_error_status(err)
						return code, json.dumps({"error": err}), None
		except asyncio.TimeoutError:
			return 0, None, "Local Home Assistant WebSocket timed out."
		except TypeError as err:
			# What aiohttp raises when a frame that is not text arrives: over
			# the size limit it hands back an error frame with code 1009.
			if "1009" not in str(err) and "TOO_BIG" not in str(err).upper():
				raise
			return 0, None, _too_large_to_relay(cmd_type)
		except aiohttp.ClientError as err:
			return 0, None, f"Local Home Assistant WebSocket error: {err}"

	async def _execute_core(
		self, method: Optional[str], path: Optional[str], body: Any,
		*, expect: Optional[str] = None, timeout: Any = None,
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Proxy one HA core REST call.  Only ``/api/...`` paths are permitted.

		The body goes back as text, which is what every JSON call wants and
		what an image cannot survive: ``resp.text()`` on a JPEG raises, so a
		camera still could not cross the relay at all. With
		``expect="base64"`` the reply is instead a JSON string of the raw
		bytes, base64-encoded, and their content type.
		"""
		portion = _safe_path_portion(path)
		if portion is None or not (portion.startswith("/api/") or portion == "/api/"):
			return 0, None, "Refusing to execute a non-/api path."
		method = (method or "GET").upper()
		if method not in RELAY_ALLOWED_METHODS:
			return 0, None, f"Unsupported method: {method}"
		base, token = self._resolve_local()
		if not token:
			return 0, None, (
				"No local access token available; the component could not mint "
				"one (no owner user?) and none is configured in the relay options."
			)
		url = base + path
		headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
		send: dict[str, Any] = {"json": body if body is not None else None}
		binary = _binary_body(method, portion, body)
		if isinstance(binary, str):
			return 0, None, binary
		if binary is not None:
			data, extra = binary
			headers.update(extra)
			send = {"data": data}
		session = self._get_session()
		try:
			async with session.request(
				method,
				url,
				headers=headers,
				timeout=aiohttp.ClientTimeout(total=_core_call_timeout(timeout)),
				**send,
			) as resp:
				if expect == "base64":
					raw = await resp.read()
					if len(raw) > RELAY_RPC_MAX_BINARY_BYTES:
						return 0, None, (
							f"Response too large to relay ({len(raw)} bytes; "
							f"limit {RELAY_RPC_MAX_BINARY_BYTES})."
						)
					return resp.status, json.dumps({
						"content_type": resp.headers.get("Content-Type", ""),
						"base64": base64.b64encode(raw).decode("ascii"),
					}), None
				text = await resp.text()
				return resp.status, text, None
		except asyncio.TimeoutError:
			return 0, None, "Local Home Assistant timed out."
		except aiohttp.ClientError as err:
			return 0, None, f"Local Home Assistant error: {err}"

	async def _execute_esphome(
		self, method: Optional[str], path: Optional[str], body: Any
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Proxy one ESPHome dashboard REST call (list / version / read+write YAML).

		Only the allow-listed REST paths/methods are permitted; the streaming build
		The ESPHome dashboard REST subset (list / version / YAML read-write),
		plus Vome's ``/migrate`` and ``/vome-remote-build`` translations.
		Streaming compile/upload is not tunnelled.  ``body`` for a YAML write
		is sent verbatim as ``application/yaml``; a remote-build pair is a
		JSON object; reads carry no body.
		"""
		# Exact match on the path portion (query excluded) — a prefix check would
		# let /devices-x or /edit/../delete slip through.
		portion = _safe_path_portion(path)
		if portion is None or portion not in ESPHOME_ALLOWED_PATHS:
			return 0, None, "Refusing to proxy a non-allowlisted ESPHome path."
		method = (method or "GET").upper()
		if method not in ESPHOME_ALLOWED_METHODS:
			return 0, None, f"Unsupported ESPHome method: {method}"
		base, problem = await self._resolve_esphome_base()
		if not base:
			return 0, None, problem or (
				"ESPHome dashboard not found. Install the ESPHome add-on, or set the "
				"ESPHome dashboard URL in the Vome relay options."
			)
		# /edit was removed when ESPHome split the dashboard out; the path now
		# serves the single-page app, so a read returned HTML and a write went
		# nowhere. Keep the relay's stable contract and translate here.
		if portion == ESPHOME_REMOTE_BUILD_PATH:
			return await self._esphome_remote_build(method, body)
		if portion in ("/edit", "/migrate"):
			return await self._esphome_config_via_ws(base, path, method, body)
		url = base + path
		session = self._get_session()
		# A YAML write is raw text; everything else is a bodyless read.
		data = body if isinstance(body, str) else None
		headers = {"Content-Type": "application/yaml"} if data is not None else {}
		try:
			async with session.request(
				method,
				url,
				headers=headers,
				data=data,
				timeout=aiohttp.ClientTimeout(total=RELAY_RPC_TIMEOUT),
			) as resp:
				text = await resp.text()
				return resp.status, text, None
		except asyncio.TimeoutError:
			return 0, None, "ESPHome dashboard timed out."
		except aiohttp.ClientError as err:
			# The cached address may be stale (add-on stopped or restarted since
			# discovery) — drop it so the next call re-discovers.
			self._esphome_base_cache = None
			return 0, None, (
				f"ESPHome dashboard error: {err}. "
				"Check the ESPHome add-on is running, then retry."
			)

	async def _esphome_remote_build(
		self, method: str, body: Any
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Drive Device Builder pairing against a Vome compile box.

		The house dashboard dials the compile host; we only send the local
		``remote_build/preview_pair`` + ``request_pair`` commands. Hostname
		must be a public FQDN — a LAN or loopback target would pair this
		home with whatever answered, which is not a Vome compile box —
		unless Vome also sends the box's fingerprint (``pin_sha256``): then
		whatever answers must be that box, so a private address is safe too.
		A Vome-hosted home needs that, as it cannot reach its own host's
		public address (GamlaBio Hosted, 13 Nov 2026).
		"""
		if method != "POST":
			return 0, None, f"Unsupported ESPHome method: {method}"
		payload = body
		if isinstance(body, str):
			try:
				payload = json.loads(body)
			except (ValueError, TypeError):
				return 0, None, "Pairing body must be JSON."
		if not isinstance(payload, dict):
			return 0, None, "Pairing body must be a JSON object."
		hostname = str(payload.get("hostname") or "").strip().lower().rstrip(".")
		try:
			port = int(payload.get("port"))
		except (TypeError, ValueError):
			return 0, None, "Pairing port must be an integer."
		pairing_key = str(payload.get("pairing_key") or "").strip()
		expected_pin = normalize_pin(payload.get("pin_sha256") or "")
		if expected_pin and len(expected_pin) != 64:
			return 0, None, "The build server's fingerprint is not a SHA-256."
		if not _valid_public_build_host(hostname) and not (
			expected_pin and _private_v4_build_host(hostname)
		):
			return 0, None, "Refusing to pair with a host that is not a public DNS name."
		if port < 1024 or port > 65535:
			return 0, None, "Pairing port is out of range."
		if not 8 <= len(pairing_key) <= 40 or not re.match(r"^[A-Za-z0-9-]+$", pairing_key):
			return 0, None, "Pairing key is not the shape Device Builder prints."
		base, problem = await self._resolve_esphome_base()
		if not base:
			return 0, None, problem or (
				"ESPHome dashboard not found. Install the ESPHome add-on (2026.6 "
				"or newer), or set the ESPHome dashboard URL in the Vome relay options."
			)
		try:
			local = await self._get_session().ws_connect(
				_to_ws_url(base, WS_PATH), heartbeat=30
			)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			self._esphome_base_cache = None
			return 0, None, f"ESPHome dashboard error: {err}"
		try:
			session = EsphomeWsSession(local)
			await session.handshake(ESPHOME_REMOTE_BUILD_TIMEOUT)
			result = await session.pair_remote_build(
				hostname, port, pairing_key, ESPHOME_REMOTE_BUILD_TIMEOUT,
				expected_pin=expected_pin or None,
			)
			return 200, json.dumps(result), None
		except EsphomeWsError as err:
			detail = str(err)
			if "unknown command" in detail.lower() or "not found" in detail.lower():
				return 0, None, (
					"This ESPHome add-on does not support remote compile. Update "
					"ESPHome Device Builder to 2026.6 or newer."
				)
			return 0, None, detail
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			return 0, None, f"ESPHome dashboard error: {err}"
		finally:
			with suppress(Exception):
				await local.close()

	async def _esphome_config_via_ws(
		self, base: str, path: str, method: str, body: Any
	) -> tuple[int, Optional[str], Optional[str]]:
		"""Serve /edit and /migrate over the dashboard's /ws API.

		Answers in the shape the old ``/edit`` REST endpoint did — raw YAML for a
		read, empty body for a write — so the portal and MCP above keep working
		unchanged against an endpoint ESPHome has since deleted.
		"""
		portion = _safe_path_portion(path) or ""
		configuration = ""
		if "?" in path:
			query = path.split("?", 1)[1]
			for part in query.split("&"):
				key, _, value = part.partition("=")
				if key == "configuration":
					configuration = unquote(value)
		if not ESPHOME_CONFIG_RE.match(configuration):
			return 0, None, "Invalid ESPHome configuration filename."
		if configuration.lower() == ESPHOME_SECRETS_FILENAME:
			return 0, None, (
				"Refusing to read or write secrets.yaml. It holds the credentials for "
				"every device (wifi, API encryption, OTA), and a device's YAML refers to "
				"them by name rather than by value."
			)
		try:
			local = await self._get_session().ws_connect(
				_to_ws_url(base, WS_PATH), heartbeat=30
			)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			self._esphome_base_cache = None
			return 0, None, f"ESPHome dashboard error: {err}"
		try:
			session = EsphomeWsSession(local)
			await session.handshake(RELAY_RPC_TIMEOUT)
			if portion == "/migrate":
				report = await session.pending_migrations(configuration, RELAY_RPC_TIMEOUT)
				return 200, json.dumps(report), None
			if method == "GET":
				yaml_text = await session.call(
					"devices/get_config", {"configuration": configuration}, RELAY_RPC_TIMEOUT
				)
				return 200, yaml_text if isinstance(yaml_text, str) else "", None
			await session.call(
				"devices/update_config",
				{"configuration": configuration, "content": body if isinstance(body, str) else ""},
				RELAY_RPC_TIMEOUT,
			)
			return 200, "", None
		except EsphomeWsError as err:
			return 0, None, str(err)
		except (aiohttp.ClientError, asyncio.TimeoutError) as err:
			return 0, None, f"ESPHome dashboard error: {err}"
		finally:
			with suppress(Exception):
				await local.close()

	async def _resolve_esphome_base(self) -> tuple[Optional[str], Optional[str]]:
		"""Return ``(base_url, None)`` or ``(None, problem)`` for the dashboard.

		An explicitly configured URL wins; otherwise, on HAOS / Supervised installs
		the ESPHome add-on is discovered via the Supervisor API.  Only a *started*
		add-on is reachable, so the add-on state is checked here and reported
		clearly instead of surfacing an opaque connect error.  Successful lookups
		are cached; the cache is dropped after a connection failure so a restarted
		add-on is re-discovered.
		"""
		if self._esphome_url:
			return self._esphome_url, None
		if self._esphome_base_cache:
			return self._esphome_base_cache, None
		supervisor, problem = _supervisor_client(self._hass)
		if supervisor is None:
			return None, problem or (
				"ESPHome dashboard not found. Set the ESPHome dashboard URL in the "
				"Vome relay options (no Supervisor on this install)."
			)
		installed, problem = await self._supervisor_call(supervisor.addons.list())
		if installed is None:
			return None, problem
		addons = [
			{
				"slug": getattr(addon, "slug", None),
				"name": getattr(addon, "name", None),
				"state": _plain(getattr(addon, "state", None)),
			}
			for addon in installed
			if "esphome" in (getattr(addon, "slug", None) or "")
		]
		if not addons:
			return None, (
				"ESPHome add-on not found. Install the ESPHome Device Builder add-on, "
				"or set the ESPHome dashboard URL in the Vome relay options."
			)
		started = next(
			(a for a in addons if a.get("state") == ESPHOME_ADDON_STATE_STARTED), None
		)
		if started is None:
			names = ", ".join(sorted(a.get("name") or a.get("slug") or "?" for a in addons))
			return None, (
				f"The ESPHome add-on ({names}) is installed but not running. "
				"Start it under Settings → Add-ons, then retry."
			)
		slug = started.get("slug") or ""
		base = await self._esphome_base_for_addon(supervisor, slug)
		self._esphome_base_cache = base
		_LOGGER.info(
			"Relay (%s): discovered ESPHome dashboard at %s",
			self._server_id, self._esphome_base_cache,
		)
		return self._esphome_base_cache, None

	async def _esphome_base_for_addon(self, supervisor: Any, slug: str) -> str:
		"""Build the dashboard base URL for a started ESPHome add-on.

		The official add-on is host-networked with its web port disabled by
		default: nothing listens on ``<hostname>:6052``.  The dashboard sits
		behind a dynamic *ingress* port whose nginx admits only the Supervisor
		and 127.0.0.1 — and core shares the host network, so localhost is the
		admitted route (the add-on's own hassio discovery payload says the
		same).  An explicitly mapped web port takes precedence; the legacy
		``<hostname>:6052`` is kept as the last resort for third-party add-ons.
		"""
		hostname = slug.replace("_", "-")
		fallback = f"http://{hostname}:{ESPHOME_DEFAULT_PORT}"
		info, problem = await self._supervisor_call(supervisor.addons.addon_info(slug))
		if info is None:
			_LOGGER.debug(
				"Relay (%s): add-on info lookup failed (%s); falling back to %s",
				self._server_id, problem, fallback,
			)
			return fallback
		web_port = (getattr(info, "network", None) or {}).get(ESPHOME_WEB_PORT_KEY)
		if web_port:
			return f"http://{hostname}:{web_port}"
		ingress_port = getattr(info, "ingress_port", None)
		if getattr(info, "ingress", False) and ingress_port:
			return f"http://{ESPHOME_INGRESS_HOST}:{ingress_port}"
		return fallback

	async def _supervisor_call(self, call: Awaitable[Any]) -> tuple[Any, Optional[str]]:
		"""Await one Supervisor client call; return ``(result, None)`` or ``(None, problem)``.

		The client is Home Assistant's own (see :func:`_supervisor_client`), so
		how it reaches the Supervisor, and with what, is Home Assistant's
		business.  Its errors are a family of their own that older releases
		name differently, hence the broad catch: a lookup that fails for any
		reason is a problem to report, never one to raise into the relay loop.
		"""
		try:
			return await asyncio.wait_for(call, timeout=SUPERVISOR_LOOKUP_TIMEOUT), None
		except asyncio.TimeoutError:
			_LOGGER.debug("Relay (%s): Supervisor lookup timed out", self._server_id)
			return None, "Supervisor add-on lookup failed: timed out."
		except Exception as err:  # noqa: BLE001 - see docstring
			_LOGGER.debug("Relay (%s): Supervisor lookup failed: %s", self._server_id, err)
			return None, f"Supervisor add-on lookup failed: {err}"


SUPERVISOR_LOOKUP_TIMEOUT = 10


def _plain(value: Any) -> Any:
	"""An enum member's value, anything else as it is (the client's states are enums)."""
	return getattr(value, "value", value)


def _supervisor_client(hass: Optional[HomeAssistant]) -> tuple[Any, Optional[str]]:
	"""Home Assistant's own Supervisor client: ``(client, None)`` or ``(None, problem)``.

	``(None, None)`` means there is no Supervisor here (Container, Core) and
	the caller says so in its own words.

	This is the only way the integration talks to the Supervisor.  It used to
	call ``http://supervisor/addons`` itself with Core's ``SUPERVISOR_TOKEN``,
	which Home Assistant deprecated in 2026.12 (the "Deprecated use of the
	Supervisor API token" repair, raised on every home that looked up its
	ESPHome add-on) and stops accepting in 2027.6.  The client goes over the
	Supervisor's socket where there is one.

	Imported here, not at the top of the module: ``hassio`` is not installed
	on a Container install and must not be needed to load the integration.
	"""
	if hass is None or "hassio" not in getattr(hass.config, "components", ()):
		return None, None
	try:
		from homeassistant.components.hassio import get_supervisor_client
		return get_supervisor_client(hass), None
	except Exception as err:  # noqa: BLE001 - a Core without the client, or one not set up yet
		_LOGGER.debug("Supervisor client unavailable: %s", err)
		return None, f"Supervisor add-on lookup failed: {err}"


# ── Device-authorisation HTTP helpers (used by the config/options flow) ──────

async def _post_portal_json(
	session: aiohttp.ClientSession, url: str, payload: dict
) -> dict:
	"""POST JSON to the portal, raising a diagnosable error on failure.

	``raise_for_status`` alone hides the response body, which is where the
	portal explains *why* (e.g. a CSRF or proxy rejection) — include it.
	"""
	async with session.post(url, json=payload, timeout=_HTTP_TIMEOUT) as resp:
		if resp.status >= 400:
			body = (await resp.text())[:300]
			raise RuntimeError(f"Portal returned HTTP {resp.status} for {url}: {body}")
		return await resp.json()


async def async_instance_id(hass) -> str:
	"""This Home Assistant's own uuid, or "" if it will not say.

	Sent with every link request so Vome can tell "the house I already
	know" from "a new house".  Without it, unlinking and linking again
	arrived as a stranger and left the previous server holding all the
	health reports.

	Never fatal: an install that cannot produce one keeps the old
	behaviour rather than failing to link at all.
	"""
	try:
		from homeassistant.helpers import instance_id as ha_instance_id
		return str(await ha_instance_id.async_get(hass) or "")
	except Exception:  # noqa: BLE001 - older core, or storage unreadable
		try:
			return str((hass.data or {}).get("core.uuid") or "")
		except Exception:  # noqa: BLE001
			_LOGGER.debug("Could not read this instance's id", exc_info=True)
			return ""


async def async_request_device_code(
	session: aiohttp.ClientSession, portal_url: str, name: Optional[str] = None,
	instance_id: Optional[str] = None,
) -> dict:
	"""Start a device-authorisation; returns the portal's JSON (codes + URL)."""
	url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/") + RELAY_DEVICE_CODE_PATH
	return await _post_portal_json(
		session, url, {"name": name or "", "instance_id": instance_id or ""},
	)


async def async_poll_device_token(
	session: aiohttp.ClientSession, portal_url: str, device_code: str
) -> dict:
	"""Poll for approval; returns ``{'status': ...}`` (and creds once approved)."""
	url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/") + RELAY_DEVICE_TOKEN_PATH
	return await _post_portal_json(session, url, {"device_code": device_code})


# ── The health score, before there is an account ────────────────────────────

async def async_request_guest_run(
	session: aiohttp.ClientSession,
	portal_url: str,
	name: Optional[str] = None,
	use_ai: bool = True,
	instance_id: Optional[str] = None,
) -> dict:
	"""Open a login-free health-score run for this Home Assistant.

	One call does what the device-code dance needs three screens for: Vome
	opens a throwaway account, provisions the relay link, queues the check,
	and answers with ``{server_id, relay_secret, relay_ws_url, report_id,
	claim_url, expires_at, remote_url}``.  Nothing is typed and nobody
	signs up; the whole run deletes itself in a day unless its owner
	opens ``claim_url`` and does.
	"""
	url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/") + RELAY_GUEST_PATH
	return await _post_portal_json(session, url, {
		"name": name or "",
		"use_ai": use_ai,
		"instance_id": instance_id or "",
	})


# ── An MCP key, before there is an account ──────────────────────────────────

async def async_request_agent_key(
	session: aiohttp.ClientSession,
	portal_url: str,
	name: Optional[str] = None,
	instance_id: Optional[str] = None,
	scopes: Optional[list] = None,
) -> dict:
	"""Ask Vome for a coding-agent key for this Home Assistant.

	The one call that needs no credential of any kind: Vome opens a
	throwaway account, provisions the relay link, mints a key scoped to
	this house alone and answers with ``{server_id, relay_secret,
	relay_ws_url, token, scopes, expires_at, mcp}`` — where ``mcp`` is
	the paste-ready ``mcp.json``.  It ends in two days unless its owner
	signs in.

	A refusal is raised with Vome's own wording rather than a status
	code, because the two that matter are both things to tell a person:
	this house already has a key, or too many are being trialled at
	once.
	"""
	url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/") + RELAY_AGENT_PATH
	payload = {
		"name": name or "",
		"instance_id": instance_id or "",
	}
	if scopes is not None:
		payload["scopes"] = list(scopes)
	async with session.post(url, json=payload, timeout=_HTTP_TIMEOUT) as resp:
		try:
			data = dict(await resp.json() or {})
		except Exception:  # noqa: BLE001 - a proxy error page, say
			data = {}
		if resp.status >= 400 or data.get("error"):
			raise RuntimeError(
				data.get("error")
				or f"Vome returned HTTP {resp.status} for {url}: {(await resp.text())[:200]}"
			)
		return data


async def async_agent_key(
	session: aiohttp.ClientSession,
	method: str,
	portal_url: str,
	secret: str,
	payload: Optional[dict] = None,
) -> dict:
	"""Read or change this house's agent key, with the secret it holds.

	``GET`` what it grants, ``PATCH`` to re-scope it in place, ``POST``
	to replace a lost one, ``DELETE`` to revoke it — none of which needs
	a browser, which is the point of the feature.
	"""
	return await _agent_request(
		session, method, portal_url, AGENT_MCP_KEY_PATH, secret, payload,
	)


async def _agent_request(
	session: aiohttp.ClientSession,
	method: str,
	portal_url: str,
	path: str,
	secret: str,
	payload: Optional[dict] = None,
) -> dict:
	"""Call an agent endpoint with the relay secret we already hold.

	Returns the decoded body with ``_status`` added, because these two
	endpoints answer meaningfully with 202 (a check is running) and 404
	(there has never been one) — treating either as a failure would turn
	"not yet" into "broken".

	That "not yet" 404 is bodyless-of-an-error (``{"status": ..., "report":
	None}``) — the *only* other 404 either endpoint sends is health-check's
	"Unknown server" (an entry whose credentials belong to a different Vome
	than its stored ``portal_url``, e.g. staging credentials with a
	production URL), which carries an ``error`` key. So checking for that
	key, not the status code, is what tells the two apart: without it, an
	"Unknown server" body sailed through as a 404 the code above already
	let pass, ``async_run_check`` read no ``status`` field off it and
	defaulted to ``"queued"``, and the button reported success while doing
	nothing.
	"""
	url = (portal_url or DEFAULT_PORTAL_URL).rstrip("/") + path
	headers = {"Authorization": f"Bearer {secret}"}
	async with session.request(
		method, url, headers=headers, json=payload, timeout=_HTTP_TIMEOUT,
	) as resp:
		if resp.status >= 500 or resp.status in (401, 403):
			body = (await resp.text())[:300]
			raise RuntimeError(f"Vome returned HTTP {resp.status} for {url}: {body}")
		try:
			data = await resp.json()
		except Exception:  # noqa: BLE001 - a proxy error page, say
			data = {}
		data = dict(data or {})
		if data.get("error"):
			raise RuntimeError(f"Vome returned HTTP {resp.status} for {url}: {data['error']}")
		data["_status"] = resp.status
		return data


async def async_fetch_health_report(
	session: aiohttp.ClientSession, portal_url: str, secret: str
) -> dict:
	"""The latest finished health report for this Home Assistant."""
	return await _agent_request(
		session, "GET", portal_url, AGENT_HEALTH_REPORT_PATH, secret,
	)


async def async_start_health_check(
	session: aiohttp.ClientSession, portal_url: str, secret: str, use_ai: bool = True
) -> dict:
	"""Ask for a fresh check on a Home Assistant that is already linked."""
	return await _agent_request(
		session, "POST", portal_url, AGENT_HEALTH_CHECK_PATH, secret,
		{"use_ai": use_ai},
	)


async def async_request_remote_address(
	session: aiohttp.ClientSession, portal_url: str, secret: str,
) -> dict:
	"""Mint or return a ``*.home.vome.io`` for a house that is already linked."""
	return await _agent_request(
		session, "POST", portal_url, AGENT_REMOTE_ADDRESS_PATH, secret, {},
	)


# ── Entry lifecycle integration ─────────────────────────────────────────────

def _relay_config(entry) -> Optional[dict]:
	"""Return the relay link dict from an entry's options, or None."""
	options = entry.options or {}
	relay = options.get(CONF_RELAY)
	if isinstance(relay, dict) and relay.get(CONF_RELAY_SERVER_ID) and relay.get(CONF_RELAY_SECRET):
		return relay
	return None


async def async_start_relay(hass: HomeAssistant, entry) -> None:
	"""Start the relay for ``entry`` if it is linked; otherwise ensure it is stopped.

	Idempotent and safe to call after an options change: it tears down any
	existing client and starts a fresh one matching the current config.
	"""
	await async_stop_relay(hass, entry)
	relay = _relay_config(entry)
	if not relay:
		return
	# A manually configured token (alternative connection) wins; otherwise mint
	# a long-lived token for the local REST API via hass.auth.
	local_token = relay.get(CONF_RELAY_LOCAL_TOKEN)
	if not local_token:
		try:
			local_token = await async_ensure_local_access_token(hass)
		except Exception as err:  # noqa: BLE001 - never block the relay on minting
			_LOGGER.error("Relay: minting a local access token failed: %s", err)
			local_token = None
	client = RelayClient(
		hass,
		server_id=relay[CONF_RELAY_SERVER_ID],
		secret=relay[CONF_RELAY_SECRET],
		ws_url=relay.get(CONF_RELAY_WS_URL),
		local_token=local_token,
		local_url=relay.get(CONF_RELAY_LOCAL_URL),
		esphome_url=relay.get(CONF_RELAY_ESPHOME_URL),
		forward_ui=bool(relay.get(CONF_RELAY_FORWARD_UI)),
		lan_routes=relay.get(CONF_RELAY_LAN_ROUTES),
		webhooks=relay.get(CONF_RELAY_WEBHOOKS),
		entry_id=entry.entry_id,
	)
	hass.data.setdefault(DOMAIN, {}).setdefault(_RELAYS_KEY, {})[entry.entry_id] = client
	client.start()
	# Not connected yet, and say so: the Remote access sensor becomes
	# available, and the Repairs clock starts, so a link that never comes
	# up after a restart is reported just like one that dropped.
	client._note_state(False)
	# Log the resolved local URL: when it is wrong the relay still connects and
	# still looks healthy, so this line is the only external evidence of what we
	# are actually dialling.
	_LOGGER.info(
		"Relay started for entry %s (%s), local core %s%s",
		entry.entry_id,
		relay[CONF_RELAY_SERVER_ID],
		client.local_url,
		" (configured override)" if relay.get(CONF_RELAY_LOCAL_URL) else " (auto-detected)",
	)


async def async_stop_relay(hass: HomeAssistant, entry) -> None:
	"""Stop and remove the relay client for ``entry`` if running."""
	relays = hass.data.get(DOMAIN, {}).get(_RELAYS_KEY, {})
	client = relays.pop(entry.entry_id, None)
	if client is not None:
		await client.stop()
	# A deliberate stop (unlink, reload, shutdown) is not an outage: the
	# Repairs issue must not be raised, or linger, for a link that is gone.
	try:
		from .relay_health import forget_relay

		forget_relay(hass, entry.entry_id)
	except Exception as err:  # noqa: BLE001
		_LOGGER.debug("Relay: repairs clean-up failed: %s", err)


def get_relay_client(hass: HomeAssistant, entry_id: str) -> Optional[RelayClient]:
	"""Return the live ``RelayClient`` for a linked entry, or ``None``.

	Public accessor so other modules (e.g. services_remote.mint_lan_tcp_token)
	don't reach into the private ``_RELAYS_KEY`` registry directly.
	"""
	return hass.data.get(DOMAIN, {}).get(_RELAYS_KEY, {}).get(entry_id)
