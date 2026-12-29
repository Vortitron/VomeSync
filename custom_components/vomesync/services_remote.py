"""Services for remote access + LAN tunnels (used by the Supervisor add-on panel).

Keeps the HA options flow and the add-on UI on the same code path: both mutate
``options.relay`` and restart the outbound relay via ``async_start_relay``.
"""
from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any, Optional
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service

from . import app_channel
from .const import (
	CONF_BACKUP,
	CONF_BACKUP_SECRET,
	CONF_RELAY,
	CONF_RELAY_FORWARD_UI,
	CONF_RELAY_LAN_ROUTES,
	CONF_RELAY_LOCAL_URL,
	CONF_RELAY_REMOTE_URL,
	CONF_RELAY_SECRET,
	CONF_RELAY_WEBHOOKS,
	CONF_RELAY_SERVER_ID,
	CONF_RELAY_WS_URL,
	DEFAULT_PORTAL_URL,
	DEFAULT_RELAY_WS_URL,
	relay_ws_url_for_portal,
	backup_secret_server_id,
	DOMAIN,
	FORWARD_HOST_KEY,
	INTEGRATION_VERSION,
	LAN_TCP_TOKEN_DEFAULT_TTL,
	LAN_TCP_TOKEN_MAX_TTL,
	WEBHOOK_MAX,
)
from .webhooks import normalise_webhooks, valid_webhook_id
from .lan_routes import (
	LAN_MAX_ROUTES,
	LAN_ROUTE_SCHEMES,
	ROUTE_ENABLED,
	ROUTE_HOST,
	ROUTE_NAME,
	ROUTE_PORT,
	ROUTE_SCHEME,
	ROUTE_SLUG,
	ROUTE_WEBSOCKET,
	find_route,
	normalise_routes,
	validate_route,
)
from .relay_client import (
	async_instance_id,
	async_poll_device_token,
	async_request_device_code,
	async_start_relay,
	async_stop_relay,
	describe_local_core_url,
	get_relay_client,
)

_LOGGER = logging.getLogger(__name__)


def _notify_backup_agents_changed(hass: HomeAssistant) -> None:
	"""Tell Home Assistant our set of backup locations changed.

	Linking or unlinking adds/removes a backup agent, but the backup page has
	already been rendered — without this it keeps showing the old set until a
	restart, which reads as "the integration is broken".  Imported lazily and
	guarded: the backup platform only exists on recent cores, and we support
	back to 2024.1.
	"""
	try:
		from .backup import async_notify_backup_agents_changed
		async_notify_backup_agents_changed(hass)
	except Exception:  # noqa: BLE001 - older core, or no backup platform
		_LOGGER.debug("Could not notify backup agent listeners", exc_info=True)

# In-flight device-authorisation codes, keyed by entry_id, kept between the
# panel's link_start and link_poll calls (the options flow keeps the equivalent
# in its own step data).
_PENDING_LINK_KEY = "_pending_link"

# Shown when HA has two Vome config entries (HACS + adding the integration
# again is the usual cause). The panel also renders this as an info card.
MULTI_ENTRY_HINT = (
	"This Home Assistant has more than one Vome integration. That usually "
	"happens after installing from HACS and adding Vome again. Keep one and "
	"delete the spare under Settings → Devices & Services so Connect and "
	"Devices stay in sync."
)


def _guard(handler):
	"""Wrap a panel-facing service so its real error reaches the UI.

	Home Assistant collapses an exception from a service handler into an
	opaque ``400: Bad Request`` over the REST API, stripping the message —
	which is exactly why the add-on panel showed a bare 400 with no clue.
	Returning ``{"error": ...}`` instead keeps the message intact all the
	way to the panel (which renders it), so failures are diagnosable.
	"""
	async def _wrapped(call: ServiceCall) -> ServiceResponse:
		try:
			return await handler(call)
		except Exception as err:  # noqa: BLE001 - deliberately surface everything
			_LOGGER.warning("vomesync.%s failed: %s", getattr(handler, "__name__", "service"), err)
			return {"error": str(err) or err.__class__.__name__}
	return _wrapped


def async_register_admin(
	hass: HomeAssistant,
	service: str,
	handler,
	*,
	schema: vol.Schema,
	supports_response: SupportsResponse = SupportsResponse.ONLY,
) -> None:
	"""Register a Vome action that only an administrator may call.

	Every Vome action changes the link, the relay, the switches or Home
	Assistant itself, or hands back something that grants access (an agent
	key, the app's secret), so a household member's account must reach none
	of them.  Automations and Home Assistant's own calls carry no user and
	still run, and the Vome app calls as the Supervisor, an administrator.
	"""
	async_register_admin_service(hass, DOMAIN, service, handler, schema, supports_response)


def _relay_entries(hass: HomeAssistant) -> list[ConfigEntry]:
	return [
		e for e in hass.config_entries.async_entries(DOMAIN)
		if isinstance((e.options or {}).get(CONF_RELAY), dict)
		and (e.options.get(CONF_RELAY) or {}).get(CONF_RELAY_SERVER_ID)
	]


def _vome_entries(hass: HomeAssistant) -> list[ConfigEntry]:
	return list(hass.config_entries.async_entries(DOMAIN))


def _entry_is_disabled(entry: ConfigEntry) -> bool:
	return getattr(entry, "disabled_by", None) is not None


def _entry_is_linked(entry: ConfigEntry) -> bool:
	relay = (entry.options or {}).get(CONF_RELAY) or {}
	return bool(relay.get(CONF_RELAY_SERVER_ID))


def _entry_title(entry: ConfigEntry) -> str:
	title = getattr(entry, "title", None) or "Vome"
	return title.strip() if isinstance(title, str) and title.strip() else "Vome"


def _entries_public(entries: list[ConfigEntry]) -> list[dict[str, Any]]:
	return [
		{
			"entry_id": e.entry_id,
			"title": _entry_title(e),
			"linked": _entry_is_linked(e),
			"disabled": _entry_is_disabled(e),
		}
		for e in entries
	]


def _preferred_vome_entry(entries: list[ConfigEntry]) -> ConfigEntry:
	"""Choose one config entry when the caller did not pass entry_id.

	A HACS install plus adding the integration again leaves two unlinked
	entries; refusing that with 'pass entry_id' made the add-on panel look
	broken while Devices (which is bound to one entry) still worked. Prefer a
	single 	linked relay; otherwise the first enabled entry, which the panel then
	echoes back on writes. Disabled leftovers (HACS rows turned off) are
	skipped so they do not steal Connect.
	"""
	if not entries:
		raise ValueError(
			"The Vome integration isn't set up in Home Assistant yet. "
			"Add it under Settings → Devices & Services, then come back here."
		)
	enabled = [e for e in entries if not _entry_is_disabled(e)] or list(entries)
	linked = [e for e in enabled if _entry_is_linked(e)]
	if linked:
		return linked[0]
	return enabled[0]


def _pick_entry(hass: HomeAssistant, entry_id: Optional[str]) -> ConfigEntry:
	entries = _relay_entries(hass)
	if entry_id:
		for e in entries:
			if e.entry_id == entry_id:
				return e
		raise ValueError(
			"That Vome link is no longer on this Home Assistant. "
			"Refresh the panel and try again."
		)
	if len(entries) == 1:
		return entries[0]
	if not entries:
		raise ValueError("No Home Assistant is linked to Vome yet")
	# Panel status now returns an entry_id so this should be rare.
	raise ValueError(MULTI_ENTRY_HINT)


def _pick_vome_entry(hass: HomeAssistant, entry_id: Optional[str]) -> ConfigEntry:
	"""Pick any Vome config entry — linked or not (used for linking/unlinking).

	Unlike ``_pick_entry`` this does not require a relay to be configured yet,
	because the whole point of the link services is to set one up.
	"""
	entries = _vome_entries(hass)
	if entry_id:
		for e in entries:
			if e.entry_id == entry_id:
				return e
		raise ValueError(
			"That Vome integration is no longer in Home Assistant. "
			"Refresh the panel and try again."
		)
	return _preferred_vome_entry(entries)


def _link_display_name(hass: HomeAssistant) -> str:
	"""Name shown for this HA in the user's Vome account (the HA instance name)."""
	location = getattr(hass.config, "location_name", "") if hass else ""
	if isinstance(location, str) and location.strip():
		return location.strip()
	return "My Home Assistant"


def _normalise_portal_url(raw: Optional[str]) -> str:
	"""Origin of the Vome site used for device-authorisation (prod or staging).

	Blank means production. Host-only values get https://. Paths and trailing
	slashes are dropped so ``https://staging.vome.io/`` and ``staging.vome.io``
	both work.
	"""
	value = (raw or "").strip() or DEFAULT_PORTAL_URL
	if "://" not in value:
		value = "https://" + value
	parsed = urlparse(value)
	if parsed.scheme not in ("http", "https"):
		raise ValueError(
			"Vome site URL must be http(s), for example https://staging.vome.io"
		)
	try:
		host = parsed.hostname
		port = parsed.port
	except ValueError:
		host = None
		port = None
	if not host:
		raise ValueError(
			"Vome site URL must be http(s), for example https://staging.vome.io"
		)
	netloc = host if port is None else f"{host}:{port}"
	return f"{parsed.scheme}://{netloc}"


async def _save_relay(hass: HomeAssistant, entry: ConfigEntry, relay: dict) -> None:
	options = dict(entry.options or {})
	options[CONF_RELAY] = relay
	hass.config_entries.async_update_entry(entry, options=options)
	await async_start_relay(hass, entry)


def _external_url_check(hass: HomeAssistant, forward_ui: bool) -> dict[str, Any]:
	"""Report whether Home Assistant knows its own public address.

	``external_url`` is what Core hands out when something needs to name this
	instance from outside — the companion app reconciling a saved server, push
	notification links, OAuth redirects.  Left unset while the friendly domain
	is serving the world, those all fall back to an address the outside cannot
	reach, and the failure is silent: the app reports a generic connection
	problem rather than "your instance does not know its own name".

	``expected`` is the friendly host we have actually served a request on, so
	it is the address the user really reaches, not a guess.  Blank until the
	domain has been visited at least once (see RelayClient._note_forward_host).
	"""
	current = ""
	with suppress(Exception):  # noqa: BLE001 - a diagnostic must not raise
		current = str(getattr(getattr(hass, "config", None), "external_url", None) or "")
	expected = _observed_forward_url(hass)
	if not forward_ui:
		# Nothing of ours depends on it, so silence rather than nag.
		return {"ok": True, "current": current, "expected": expected, "hint": ""}
	if not current:
		return {
			"ok": False,
			"current": "",
			"expected": expected,
			"hint": (
				"Home Assistant has no external address set, so it cannot tell "
				"apps and notifications how to reach it from outside."
			),
		}
	if expected and current.rstrip("/") != expected.rstrip("/"):
		return {
			"ok": False,
			"current": current,
			"expected": expected,
			"hint": (
				f"Home Assistant calls itself {current}, but it is being reached "
				f"on {expected}. Links it sends out will point at the wrong place."
			),
		}
	return {"ok": True, "current": current, "expected": expected, "hint": ""}


def _observed_forward_url(hass: HomeAssistant) -> str:
	"""The friendly-domain origin we last served a forwarded request on."""
	host = ""
	with suppress(Exception):  # noqa: BLE001 - a diagnostic must not raise
		host = str((hass.data.get(DOMAIN) or {}).get(FORWARD_HOST_KEY) or "")
	return f"https://{host}" if host else ""


def _entry_portal_url(entry: ConfigEntry) -> str:
	"""The Vome this entry was linked against."""
	# getattr rather than entry.data: this is a status payload, and it is
	# read from several call sites (and several test doubles) where the
	# entry is whatever that caller had to hand. A missing field here must
	# degrade to the default, not take the panel down.
	merged = {
		**(getattr(entry, "data", None) or {}),
		**(getattr(entry, "options", None) or {}),
	}
	try:
		return _normalise_portal_url(merged.get("portal_url")) or DEFAULT_PORTAL_URL
	except ValueError:
		# A stored value we cannot parse must not take the status payload
		# — and with it the whole panel — down.
		return DEFAULT_PORTAL_URL


def _hosted_server_id(entry: ConfigEntry) -> str:
	"""The server id if this entry authenticates via a backup key.

	That key only exists at all for a VomeHome-hosted VM (see
	``CONF_BACKUP``'s docstring in const.py): it has no relay tunnel to
	itself, so it holds no relay secret and never gets one. Its presence is
	therefore an unambiguous "this is hosted, not self-hosted" signal —
	distinct from ``linked``/``server_id`` below, which until now only ever
	looked at the relay dict and so read as "not linked" for a hosted home.
	"""
	options = getattr(entry, "options", None) or {}
	backup = options.get(CONF_BACKUP) or {}
	return backup_secret_server_id(backup.get(CONF_BACKUP_SECRET)) or ""


def remote_status_payload(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
	"""Public status dict for the add-on panel (no secrets)."""
	relay = dict((entry.options or {}).get(CONF_RELAY) or {})
	routes = normalise_routes(relay.get(CONF_RELAY_LAN_ROUTES))
	local_url, local_url_source = describe_local_core_url(
		hass, relay.get(CONF_RELAY_LOCAL_URL)
	)
	hosted_server_id = _hosted_server_id(entry)
	hosted = bool(hosted_server_id)
	# A hosted VM has no relay tunnel to gate, so the portal always serves
	# its friendly domain's HA UI — full-UI forwarding is not a toggle this
	# entry has an opinion on, the way it is for a self-hosted relay link.
	forward_ui = True if hosted else bool(relay.get(CONF_RELAY_FORWARD_UI))
	return {
		"entry_id": entry.entry_id,
		"integration_version": INTEGRATION_VERSION,
		"linked": hosted or bool(relay.get(CONF_RELAY_SERVER_ID)),
		"hosted": hosted,
		"server_id": relay.get(CONF_RELAY_SERVER_ID) or hosted_server_id,
		"forward_ui": forward_ui,
		"lan_routes": routes,
		"lan_max": LAN_MAX_ROUTES,
		"webhooks": normalise_webhooks(relay.get(CONF_RELAY_WEBHOOKS)),
		"webhook_max": WEBHOOK_MAX,
		"addon_marker": _addon_marker_present(hass),
		# Which address we dial Home Assistant on, and whether we worked it out
		# or were told. Since 2026.8 the port is a user-facing setting, so this
		# can change under a running relay.
		"local_url": local_url,
		"local_url_source": local_url_source,
		"local_url_override": relay.get(CONF_RELAY_LOCAL_URL) or "",
		# Whether Core knows the public name it is being reached on. Only
		# meaningful once full-UI forwarding is actually serving that name.
		"external_url": _external_url_check(hass, forward_ui),
		"default_portal_url": DEFAULT_PORTAL_URL,
		# Which Vome this home actually talks to, so the panel can link
		# into it (the AI Doctor lives on the report page there). Falls
		# back to the default rather than guessing at vome.io when the
		# entry was set up against staging.
		"portal_url": _entry_portal_url(entry),
		# The friendly-domain host last observed forwarding a request here —
		# so the panel can show exactly *which* Vome address this is, not
		# just that some link exists. Blank until it has been visited once.
		"forward_url": _observed_forward_url(hass),
		# Random guest/free hostname, if this house has one.  Blank until
		# someone presses Get a remote address (or runs the health score
		# from an unlinked install).  A house that linked through the
		# device-code dance can still mint one afterwards.
		"remote_url": relay.get(CONF_RELAY_REMOTE_URL) or "",
		"guest": bool(relay.get("guest")),
	}


def _addon_marker_present(hass: HomeAssistant) -> bool:
	"""Whether the Vome app is installed: it checks in, so no file is read."""
	return hass is not None and app_channel.available(hass)


def async_register_remote_services(hass: HomeAssistant) -> None:
	"""Register remote-access services (idempotent)."""
	if hass.data.setdefault(DOMAIN, {}).get("_remote_services_registered"):
		return
	hass.data[DOMAIN]["_remote_services_registered"] = True

	async def _get_status(call: ServiceCall) -> ServiceResponse:
		entries = _relay_entries(hass)
		all_entries = _vome_entries(hass)
		entry_id = call.data.get("entry_id")
		if not entries and not entry_id:
			# Not linked yet — still surface a Vome entry id so the panel can
			# drive linking. Two unlinked leftovers (HACS + add-again) used
			# to return a blank id, and Connect then failed with a raw
			# "pass entry_id" error while Devices still worked.
			chosen = _preferred_vome_entry(all_entries) if all_entries else None
			local_url, local_url_source = describe_local_core_url(hass, None)
			payload = {
				"entry_id": chosen.entry_id if chosen else "",
				"integration_version": INTEGRATION_VERSION,
				"linked": False,
				"server_id": "",
				"forward_ui": False,
				"lan_routes": [],
				"lan_max": LAN_MAX_ROUTES,
				"addon_marker": _addon_marker_present(hass),
				"local_url": local_url,
				"local_url_source": local_url_source,
				"local_url_override": "",
				"external_url": _external_url_check(hass, False),
				"vome_entries": _entries_public(all_entries),
				"default_portal_url": DEFAULT_PORTAL_URL,
			}
			if len(all_entries) > 1:
				payload["warning"] = MULTI_ENTRY_HINT
			return payload
		# Read-only status must never hard-fail on multiple linked entries:
		# pick the first so the panel loads, and warn. Writes still target a
		# specific entry via entry_id (the panel echoes back the one shown).
		if entry_id:
			entry = _pick_entry(hass, entry_id)
		else:
			entry = entries[0]
		payload = remote_status_payload(hass, entry)
		payload["vome_entries"] = _entries_public(all_entries)
		if len(all_entries) > 1:
			payload["warning"] = MULTI_ENTRY_HINT
		return payload

	async def _set_forward_ui(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		relay[CONF_RELAY_FORWARD_UI] = bool(call.data.get(CONF_RELAY_FORWARD_UI))
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _set_lan_routes(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		relay[CONF_RELAY_LAN_ROUTES] = normalise_routes(call.data.get("routes"))
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _set_relay_server(call: ServiceCall) -> ServiceResponse:
		"""Point an existing link at a different relay WebSocket URL.

		Scriptable counterpart to the options-flow ``relay_server`` step, for
		aiming a linked Home Assistant at a dev/staging relay without redoing
		the portal device-auth dance. Blank ``ws_url`` resets to the default.
		"""
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		ws_url = str(call.data.get("ws_url") or "").strip()
		if ws_url and not (ws_url.startswith("ws://") or ws_url.startswith("wss://")):
			raise ValueError("ws_url must start with ws:// or wss://")
		relay[CONF_RELAY_WS_URL] = ws_url or DEFAULT_RELAY_WS_URL
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _set_webhooks(call: ServiceCall) -> ServiceResponse:
		"""Replace the list of publicly callable webhook ids.

		Each listed webhook becomes reachable from the internet with no login —
		that is the feature — so this is an explicit allowlist the owner
		curates, never a blanket "expose webhooks" switch.
		"""
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		relay[CONF_RELAY_WEBHOOKS] = normalise_webhooks(call.data.get("webhooks"))
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _add_webhook(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		current = normalise_webhooks(relay.get(CONF_RELAY_WEBHOOKS))
		webhook_id = str(call.data.get("webhook_id") or "").strip()
		if not valid_webhook_id(webhook_id):
			raise ValueError(
				"That does not look like a Home Assistant webhook id. Copy it "
				"from the automation's webhook trigger."
			)
		if webhook_id in current:
			return remote_status_payload(hass, entry)
		if len(current) >= WEBHOOK_MAX:
			raise ValueError(f"You can publish at most {WEBHOOK_MAX} webhooks")
		relay[CONF_RELAY_WEBHOOKS] = current + [webhook_id]
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _remove_webhook(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		webhook_id = str(call.data.get("webhook_id") or "").strip()
		relay[CONF_RELAY_WEBHOOKS] = [
			w for w in normalise_webhooks(relay.get(CONF_RELAY_WEBHOOKS))
			if w != webhook_id
		]
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _set_local_url(call: ServiceCall) -> ServiceResponse:
		"""Override the address the relay dials Home Assistant on.

		Detection covers the normal cases, but it cannot see every setup — a
		reverse proxy in front of Core, a container with its own networking, a
		certificate that only matches one name.  A blank value clears the
		override and hands the decision back to detection.
		"""
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		local_url = str(call.data.get("local_url") or "").strip().rstrip("/")
		if local_url:
			parsed = urlparse(local_url)
			if parsed.scheme not in ("http", "https") or not parsed.hostname:
				raise ValueError(
					"local_url must be a full address like http://127.0.0.1:8123"
				)
			if parsed.path:
				raise ValueError("local_url must not include a path")
			relay[CONF_RELAY_LOCAL_URL] = local_url
		else:
			relay.pop(CONF_RELAY_LOCAL_URL, None)
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _set_external_url(call: ServiceCall) -> ServiceResponse:
		"""Tell Home Assistant the public address it is reached on.

		This is Core's own setting (Settings → System → Network), not ours —
		we offer it because the panel is where the problem becomes visible and
		because we are the ones who know the answer.  An empty value means
		"use the address we have actually been serving".

		``configuration.yaml`` wins over the stored value, so confirm the write
		took rather than reporting success on a silent no-op.
		"""
		entry = _pick_entry(hass, call.data.get("entry_id"))
		url = str(call.data.get("external_url") or "").strip().rstrip("/")
		if not url:
			url = _observed_forward_url(hass)
		if not url:
			raise ValueError(
				"No address to set yet — open Home Assistant on your Vome "
				"address once, then try again."
			)
		parsed = urlparse(url)
		if parsed.scheme not in ("http", "https") or not parsed.hostname:
			raise ValueError(
				"external_url must be a full address like https://home.example.com"
			)
		if parsed.path or parsed.query or parsed.fragment:
			raise ValueError("external_url must not include a path")
		await hass.config.async_update(external_url=url)
		if str(getattr(hass.config, "external_url", "") or "").rstrip("/") != url:
			raise ValueError(
				"Home Assistant did not keep that address. It is probably pinned "
				"by an 'external_url' under 'homeassistant:' in configuration.yaml "
				"— change it there instead."
			)
		return remote_status_payload(hass, entry)

	async def _add_lan_route(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		routes = normalise_routes(relay.get(CONF_RELAY_LAN_ROUTES))
		if len(routes) >= LAN_MAX_ROUTES:
			raise ValueError("Maximum number of LAN routes reached")
		existing = {r[ROUTE_SLUG] for r in routes}
		route, err = validate_route({
			ROUTE_SLUG: call.data.get(ROUTE_SLUG),
			ROUTE_NAME: call.data.get(ROUTE_NAME),
			ROUTE_HOST: call.data.get(ROUTE_HOST),
			ROUTE_PORT: call.data.get(ROUTE_PORT),
			ROUTE_SCHEME: call.data.get(ROUTE_SCHEME, "http"),
			ROUTE_ENABLED: call.data.get(ROUTE_ENABLED, True),
			ROUTE_WEBSOCKET: call.data.get(ROUTE_WEBSOCKET, True),
		}, existing_slugs=existing)
		if err or route is None:
			raise ValueError(err or "Invalid LAN route")
		relay[CONF_RELAY_LAN_ROUTES] = routes + [route]
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async def _remove_lan_route(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		slug = str(call.data.get(ROUTE_SLUG) or "").strip().lower()
		routes = [
			r for r in normalise_routes(relay.get(CONF_RELAY_LAN_ROUTES))
			if r.get(ROUTE_SLUG) != slug
		]
		relay[CONF_RELAY_LAN_ROUTES] = routes
		await _save_relay(hass, entry, relay)
		return remote_status_payload(hass, entry)

	async_register_admin(
		hass, "get_remote_status", _guard(_get_status),
		schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
		supports_response=SupportsResponse.ONLY,
	)
	# NB: the panel calls every service below over REST with ?return_response,
	# and always consumes the returned status dict. They MUST therefore be
	# SupportsResponse.ONLY, not OPTIONAL — an OPTIONAL service invoked with
	# return_response over the REST API is rejected as a bare "400: Bad
	# Request" (no message), which is exactly what the panel was hitting on
	# every write while the ONLY-typed get_remote_status worked fine.
	async_register_admin(
		hass, "set_forward_ui", _guard(_set_forward_ui),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required(CONF_RELAY_FORWARD_UI): cv.boolean,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "set_lan_routes", _guard(_set_lan_routes),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("routes"): list,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "set_relay_server", _set_relay_server,
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("ws_url", default=""): cv.string,
		}),
		supports_response=SupportsResponse.OPTIONAL,
	)
	async_register_admin(
		hass, "set_webhooks", _guard(_set_webhooks),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("webhooks"): list,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "add_webhook", _guard(_add_webhook),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("webhook_id"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "remove_webhook", _guard(_remove_webhook),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("webhook_id"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "set_local_url", _guard(_set_local_url),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("local_url", default=""): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "set_external_url", _guard(_set_external_url),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("external_url", default=""): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "add_lan_route", _guard(_add_lan_route),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required(ROUTE_SLUG): cv.string,
			vol.Optional(ROUTE_NAME, default=""): cv.string,
			vol.Required(ROUTE_HOST): cv.string,
			vol.Required(ROUTE_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
			vol.Optional(ROUTE_SCHEME, default="http"): vol.In(list(LAN_ROUTE_SCHEMES)),
			vol.Optional(ROUTE_ENABLED, default=True): cv.boolean,
			vol.Optional(ROUTE_WEBSOCKET, default=True): cv.boolean,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "remove_lan_route", _guard(_remove_lan_route),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required(ROUTE_SLUG): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	async def _mint_lan_tcp_token(call: ServiceCall) -> ServiceResponse:
		entry = _pick_entry(hass, call.data.get("entry_id"))
		relay = dict((entry.options or {}).get(CONF_RELAY) or {})
		routes = normalise_routes(relay.get(CONF_RELAY_LAN_ROUTES))
		slug = str(call.data.get(ROUTE_SLUG) or "").strip().lower()
		route = find_route(routes, slug)
		if route is None or route.get(ROUTE_SCHEME) != "tcp":
			raise ValueError(
				f"No enabled tcp-scheme LAN route named '{slug}'. "
				"Add one first (scheme: tcp) via the options flow or the panel."
			)
		client = get_relay_client(hass, entry.entry_id)
		if client is None:
			raise ValueError("Vome relay is not connected for this Home Assistant")
		ttl = int(call.data.get("ttl_seconds") or LAN_TCP_TOKEN_DEFAULT_TTL)
		ttl = max(60, min(ttl, LAN_TCP_TOKEN_MAX_TTL))
		token, error = await client.request_lan_tcp_token(slug, ttl)
		if error:
			raise ValueError(error)
		return {"token": token, "slug": slug, "ttl_seconds": ttl}

	async_register_admin(
		hass, "mint_lan_tcp_token", _guard(_mint_lan_tcp_token),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required(ROUTE_SLUG): cv.string,
			vol.Optional("ttl_seconds"): vol.Coerce(int),
		}),
		supports_response=SupportsResponse.ONLY,
	)

	# ── In-app account linking (device-authorisation) ────────────────────────
	# Mirror of the options-flow link_vome steps as panel-callable services, so
	# a user can connect this Home Assistant to their Vome account without
	# leaving the add-on. link_start fetches a code; link_poll checks approval
	# and, once granted, stores the relay credentials and starts the relay.

	async def _link_start(call: ServiceCall) -> ServiceResponse:
		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		linked_to = ((entry.options or {}).get(CONF_RELAY) or {}).get(CONF_RELAY_SERVER_ID)
		if linked_to:
			# Which row, too: a hosted home restored from a physical install
			# stays linked to its old relay, and Vome uses that link for the
			# hosted row's files and ESPHome once it knows which one it is.
			# A row id, not a credential.
			return {
				"status": "already_linked",
				"entry_id": entry.entry_id,
				"relay_server_id": str(linked_to),
			}
		portal_url = _normalise_portal_url(call.data.get("portal_url"))
		prefetched = str(call.data.get("device_code") or "").strip()
		if prefetched:
			# The add-on already talked to the configured Vome site. Store that
			# code instead of fetching again (Core was still hitting production).
			pending = {
				"device_code": prefetched,
				"user_code": str(call.data.get("user_code") or ""),
				"portal_url": portal_url,
				"verification_uri": str(call.data.get("verification_uri") or "").strip()
				or (portal_url + "/account/link-ha"),
			}
			started = {
				"interval": call.data.get("interval") or 5,
				"expires_in": call.data.get("expires_in") or 900,
			}
		else:
			session = async_get_clientsession(hass)
			started = await async_request_device_code(
				session, portal_url, name=_link_display_name(hass),
				# So a re-link lands on the row this house already has —
				# see relay_servers.find_relay_for_instance at the portal.
				instance_id=await async_instance_id(hass),
			)
			pending = {
				"device_code": started.get("device_code"),
				"user_code": started.get("user_code"),
				"portal_url": portal_url,
				"verification_uri": started.get("verification_uri")
				or (portal_url + "/account/link-ha"),
			}
		if not pending["device_code"]:
			raise ValueError("Vome did not return a device code — try again.")
		hass.data.setdefault(DOMAIN, {}).setdefault(_PENDING_LINK_KEY, {})[entry.entry_id] = pending
		return {
			"status": "started",
			"entry_id": entry.entry_id,
			"user_code": pending["user_code"] or "",
			"verification_uri": pending["verification_uri"],
			"portal_url": portal_url,
			"interval": int(started.get("interval") or 5),
			"expires_in": int(started.get("expires_in") or 900),
		}

	async def _link_poll(call: ServiceCall) -> ServiceResponse:
		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		pending = hass.data.get(DOMAIN, {}).get(_PENDING_LINK_KEY, {}).get(entry.entry_id)
		if not pending or not pending.get("device_code"):
			return {"status": "no_pending"}
		session = async_get_clientsession(hass)
		portal_url = pending.get("portal_url") or DEFAULT_PORTAL_URL
		result = await async_poll_device_token(
			session, portal_url, pending["device_code"]
		)
		status = result.get("status")
		if status == "approved":
			relay = {
				CONF_RELAY_SERVER_ID: result.get("server_id"),
				CONF_RELAY_SECRET: result.get("relay_secret"),
				CONF_RELAY_WS_URL: relay_ws_url_for_portal(
					portal_url, result.get("relay_ws_url")
				),
			}
			options = dict(entry.options or {})
			options[CONF_RELAY] = relay
			# The credential just granted only works against the Vome that
			# granted it. Without this, every later call falls through
			# _entry_portal_url()'s default to production regardless of
			# which site this house actually linked against (e.g. staging)
			# — the health check would then ask production about a server
			# id it has never heard of, get back "Unknown server", and (
			# before relay_client._agent_request also got fixed) that
			# error quietly read as success.
			options["portal_url"] = portal_url
			hass.config_entries.async_update_entry(entry, options=options)
			await async_start_relay(hass, entry)
			_notify_backup_agents_changed(hass)
			hass.data.get(DOMAIN, {}).get(_PENDING_LINK_KEY, {}).pop(entry.entry_id, None)
			return {"status": "linked", "server_id": relay[CONF_RELAY_SERVER_ID] or ""}
		if status == "pending":
			return {
				"status": "pending",
				"user_code": pending.get("user_code") or "",
				"verification_uri": pending.get("verification_uri") or "",
			}
		# expired / unknown — drop the stale code so the panel starts over.
		hass.data.get(DOMAIN, {}).get(_PENDING_LINK_KEY, {}).pop(entry.entry_id, None)
		return {"status": "expired"}

	async def _unlink(call: ServiceCall) -> ServiceResponse:
		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		options = dict(entry.options or {})
		was_linked = bool(options.pop(CONF_RELAY, None))
		hass.config_entries.async_update_entry(entry, options=options)
		await async_stop_relay(hass, entry)
		_notify_backup_agents_changed(hass)
		hass.data.get(DOMAIN, {}).get(_PENDING_LINK_KEY, {}).pop(entry.entry_id, None)
		return {"status": "unlinked", "was_linked": was_linked}

	async_register_admin(
		hass, "link_start", _guard(_link_start),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("portal_url"): cv.string,
			vol.Optional("device_code"): cv.string,
			vol.Optional("user_code"): cv.string,
			vol.Optional("verification_uri"): cv.string,
			vol.Optional("interval"): vol.Coerce(int),
			vol.Optional("expires_in"): vol.Coerce(int),
		}),
		supports_response=SupportsResponse.ONLY,
	)
	_link_follow_schema = vol.Schema({vol.Optional("entry_id"): cv.string})
	for _name, _handler in (
		("link_poll", _link_poll),
		("unlink", _unlink),
	):
		async_register_admin(
			hass, _name, _guard(_handler),
			schema=_link_follow_schema, supports_response=SupportsResponse.ONLY,
		)
	# ── The health score ────────────────────────────────────────────────
	# The one action that works before anything is set up: a Home
	# Assistant with no Vome account gets a temporary link, a check and a
	# result, and only then is anyone asked to sign in.  See health_score.py.

	async def _health_score_run(call: ServiceCall) -> ServiceResponse:
		from . import health_score

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		use_ai = bool(call.data.get("use_ai", True))
		result = await health_score.async_run_check(hass, entry, use_ai=use_ai)
		# Watch for the result in the background: the service returns now so
		# the panel (or the button) is not held open for two minutes, and the
		# sensor and a notification carry the answer when it lands.
		hass.async_create_task(health_score.async_watch_for_report(
			hass, entry, report_id=result.get("report_id") or ""))
		return result

	async def _health_score_get(call: ServiceCall) -> ServiceResponse:
		from . import health_score

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		if call.data.get("refresh", True):
			await health_score.async_refresh_report(hass, entry)
		report = health_score.stored_report(hass, entry.entry_id)
		links = health_score.panel_links(entry, report)
		return {
			"report": report,
			"saved_to_account": not health_score.is_guest(entry),
			"keep_it_url": links["keep_it_url"],
			"deleted_in_seconds": health_score.guest_seconds_left(entry),
			"server_id": links["server_id"],
			"portal_url": links["portal_url"],
			"health_url": links["health_url"],
			"share_url": links["share_url"],
			"card_url": links["card_url"],
			"online_url": links["online_url"],
			"remote_url": links["remote_url"],
			"card_included": bool((report or {}).get("card_included")),
		}

	async_register_admin(
		hass, "health_score_run", _guard(_health_score_run),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("use_ai", default=True): cv.boolean,
		}),
		supports_response=SupportsResponse.ONLY,
	)
	async_register_admin(
		hass, "health_score_get", _guard(_health_score_get),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Optional("refresh", default=True): cv.boolean,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	async def _get_remote_address(call: ServiceCall) -> ServiceResponse:
		from . import guest_remote

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		return await guest_remote.async_ensure_address(hass, entry)

	async_register_admin(
		hass, "get_remote_address", _guard(_get_remote_address),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	# ── The coding-agent key ────────────────────────────────────────────
	# The other action that works before there is an account: tick the
	# permissions, get a key and a paste-ready mcp.json, and never open a
	# browser.  It ends in two days unless somebody signs in.  See
	# agent_key.py.

	async def _agent_key_state(call: ServiceCall) -> ServiceResponse:
		from . import agent_key

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		return await agent_key.async_panel_state(hass, entry)

	async def _agent_key_issue(call: ServiceCall) -> ServiceResponse:
		from . import agent_key

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		issued = await agent_key.async_request_key(
			hass, entry, scopes=call.data.get("scopes"),
		)
		_notify_backup_agents_changed(hass)
		# The key itself is returned exactly once, to whoever pressed the
		# button.  Vome keeps a hash and this integration keeps nothing:
		# anything that stored it would be a second place to steal it from.
		return {
			"status": "issued",
			"token": issued.get("token") or "",
			"scopes": issued.get("scopes") or [],
			"expires_at": issued.get("expires_at"),
			"server_id": issued.get("server_id") or "",
			"mcp": issued.get("mcp") or {},
		}

	async def _agent_key_scopes(call: ServiceCall) -> ServiceResponse:
		from . import agent_key

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		return await agent_key.async_set_scopes(hass, entry, call.data.get("scopes"))

	async def _agent_key_reissue(call: ServiceCall) -> ServiceResponse:
		from . import agent_key

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		issued = await agent_key.async_reissue(hass, entry)
		return {
			"status": "issued",
			"token": issued.get("token") or "",
			"scopes": issued.get("scopes") or [],
			"expires_at": issued.get("expires_at"),
			"mcp": issued.get("mcp") or {},
		}

	async def _agent_key_revoke(call: ServiceCall) -> ServiceResponse:
		from . import agent_key

		entry = _pick_vome_entry(hass, call.data.get("entry_id"))
		result = await agent_key.async_revoke(hass, entry)
		_notify_backup_agents_changed(hass)
		return result

	_agent_scope_schema = vol.Schema({
		vol.Optional("entry_id"): cv.string,
		vol.Optional("scopes"): vol.All(cv.ensure_list, [cv.string]),
	})
	_agent_plain_schema = vol.Schema({vol.Optional("entry_id"): cv.string})
	for _name, _handler, _schema in (
		("agent_key_state", _agent_key_state, _agent_plain_schema),
		("agent_key_issue", _agent_key_issue, _agent_scope_schema),
		("agent_key_scopes", _agent_key_scopes, _agent_scope_schema),
		("agent_key_reissue", _agent_key_reissue, _agent_plain_schema),
		("agent_key_revoke", _agent_key_revoke, _agent_plain_schema),
	):
		async_register_admin(
			hass, _name, _guard(_handler), schema=_schema,
			# ONLY, not OPTIONAL: the panel calls every service over REST
			# with ?return_response, and Home Assistant rejects an
			# OPTIONAL-response service invoked that way with a bare 400.
			supports_response=SupportsResponse.ONLY,
		)

	# ── The Vome app ────────────────────────────────────────────────────
	# Where the app listens, so the YAML this integration may not write can
	# be handed to it.  See app_channel.py.

	async def _app_check_in(call: ServiceCall) -> ServiceResponse:
		return app_channel.check_in(hass, call.data.get("url"))

	async_register_admin(
		hass, "app_check_in", _guard(_app_check_in),
		schema=vol.Schema({vol.Required("url"): cv.string}),
	)

	_LOGGER.debug("Registered Vome remote-access services")
