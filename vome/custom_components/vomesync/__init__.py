"""VomeSync Home Assistant Integration."""
import inspect
import json
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from .const import DOMAIN, CONF_SERVER_URL, CONF_SWITCH_UID
from .coordinator import VomeSyncCoordinator
from .naming import build_entry_title, is_default_entry_title
from .relay_client import async_start_relay, async_stop_relay

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SWITCH, Platform.SENSOR, Platform.BINARY_SENSOR]
_LOADED_PLATFORMS = f"{DOMAIN}_loaded_platforms"

# Option keys whose values are secrets and must never be logged verbatim.
_SENSITIVE_OPTION_KEYS = frozenset({"secret", "local_token", "token", "password"})


def _redacted_options(options):
	"""Return a shallow copy of the config-entry options safe to log.

	Secret values (relay secret, optional local HA token) are replaced with a
	``***`` marker; nested dicts (e.g. the ``relay`` sub-dict) are redacted too.
	Presence is preserved so the logs still show how the entry is configured.
	"""
	def _clean(value):
		if isinstance(value, dict):
			return {
				k: ("***" if k in _SENSITIVE_OPTION_KEYS and v else _clean(v))
				for k, v in value.items()
			}
		return value

	return _clean(dict(options or {}))


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
	"""Set up VomeSync integration from configuration.yaml."""
	hass.data.setdefault(DOMAIN, {})
	# Services are hass-scoped, not entry-scoped: register them here so they
	# exist even when an entry fails to set up. Otherwise every vomesync.*
	# call surfaces as a bare "400: Bad Request" (ServiceNotFound) in the
	# add-on panel, with no hint of the real problem.
	_register_services(hass)
	_register_http_views(hass)
	_register_chat(hass)
	_register_ws_commands(hass)
	_register_viewer_token(hass)
	return True


def _register_ws_commands(hass: HomeAssistant) -> None:
	"""Vome's WebSocket commands: the commands the home accepts, and other
	integrations' AI tools."""
	from .ws_commands import async_register_ws_commands
	async_register_ws_commands(hass)
	from .llm_tools import async_register_llm_tools
	async_register_llm_tools(hass)


def _register_viewer_token(hass: HomeAssistant) -> None:
	"""``vomesync/viewer_token``: a read-only login for dashboard screenshots."""
	from .viewer_token import async_register_viewer_token
	async_register_viewer_token(hass)


def _register_chat(hass: HomeAssistant) -> None:
	"""The AI chat tools: Assist's "Vome" LLM API and the panel's actions."""
	if hass.data.setdefault(DOMAIN, {}).get("_chat_registered"):
		return
	hass.data[DOMAIN]["_chat_registered"] = True
	from .chat_tools import async_register_chat_services
	from .llm_api import async_register_llm_api
	async_register_chat_services(hass)
	async_register_llm_api(hass)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
	"""Set up VomeSync from a config entry."""
	_LOGGER.info("Setting up VomeSync integration")
	_LOGGER.debug("Entry data keys: %s", list(entry.data.keys()))
	_LOGGER.debug("Entry options keys: %s", list(entry.options.keys()) if entry.options else "None")
	# NEVER log entry.options verbatim: the relay dict holds a live relay
	# secret (and optionally a local HA token).  Log a redacted summary so the
	# credential can't leak into home-assistant.log / log aggregators.
	_LOGGER.debug("Entry options (redacted): %s", _redacted_options(entry.options))

	try:
		server_url = entry.data.get(CONF_SERVER_URL, "")
	except Exception:  # noqa: BLE001
		server_url = ""
	desired_title = build_entry_title(server_url)
	if desired_title and is_default_entry_title(entry.title) and entry.title != desired_title:
		result = hass.config_entries.async_update_entry(entry, title=desired_title)
		if inspect.isawaitable(result):
			await result
	
	# Create coordinator
	coordinator = VomeSyncCoordinator(hass, entry)

	# Store coordinator
	hass.data.setdefault(DOMAIN, {})
	hass.data[DOMAIN][entry.entry_id] = coordinator

	_register_services(hass)
	_register_http_views(hass)

	# Start the outbound relay FIRST: remote access (the panel, LAN tunnels,
	# UI forwarding) must never be hostage to the switch-sync API. It only
	# needs the entry options, and async_start_relay is idempotent.
	await async_start_relay(hass, entry)

	# TURN for WebRTC cameras: never blocks setup, does nothing until Vome
	# turns it on for this home.
	from .ice_servers import async_start_ice_servers
	await async_start_ice_servers(hass, entry)
	from .e2e_remote import async_start_e2e
	await async_start_e2e(hass, entry)
	# A temporary link (agent-key trial, guest health run) warns in Repairs
	# before it runs out.  Never blocks setup.
	try:
		from .trial_clock import async_start as async_start_trial_clock
		async_start_trial_clock(hass, entry)
	except Exception as err:  # noqa: BLE001
		_LOGGER.debug("Link-ending check not started: %s", err)

	# Switch sync is best-effort at startup: the coordinator refreshes on its
	# regular interval, so a failed first fetch degrades switch entities
	# until the API recovers instead of killing the whole entry (which would
	# also take down the relay and every service the panel depends on).
	try:
		await coordinator.async_config_entry_first_refresh()
		await coordinator.async_setup_entity_links()
	except Exception as err:  # noqa: BLE001
		_LOGGER.warning(
			"Initial switch sync failed; switch entities may be empty until "
			"the next poll succeeds. Remote access is unaffected. Error: %s",
			err,
		)

	# Setup platforms (entities will be created from coordinator data).
	# The AI services' two (ai_task, stt) only when the owner turned them
	# on; what was loaded is remembered so unload matches it even after
	# the option changes.
	from . import home_ai
	loaded = PLATFORMS + home_ai.platforms(entry)
	hass.data.setdefault(_LOADED_PLATFORMS, {})[entry.entry_id] = loaded
	await hass.config_entries.async_forward_entry_setups(entry, loaded)

	# The last health report, back onto its sensor: Home Assistant forgets
	# it on every restart and Vome does not. Off the setup path, so a slow
	# or absent Vome costs the entry nothing.
	from . import health_score
	entry.async_create_background_task(
		hass, health_score.async_restore_report(hass, entry), f"{DOMAIN} health report",
	)

	pending_uid = (entry.data or {}).get(CONF_SWITCH_UID)
	if pending_uid:
		uid = str(pending_uid).strip()
		if uid:
			initial_access_key = str((entry.data or {}).get("initial_access_key", "") or "").strip()
			try:
				ok = await coordinator.subscribe_to_switch(uid, access_key=initial_access_key or None)
			except Exception as err:  # noqa: BLE001
				ok = False
				_LOGGER.warning("Initial switch subscribe raised (uid=%s): %s", uid, err)
			if ok:
				_LOGGER.info("Initial switch subscribed from setup (uid=%s)", uid)
			else:
				_LOGGER.warning(
					"Initial switch UID could not be subscribed; add via options flow (uid=%s)",
					uid,
				)
		new_data = dict(entry.data)
		new_data.pop(CONF_SWITCH_UID, None)
		new_data.pop("initial_access_key", None)
		hass.config_entries.async_update_entry(entry, data=new_data)

	return True


def _get_coordinator_for_service(hass: HomeAssistant, entry_id: str | None) -> VomeSyncCoordinator:
	"""Resolve coordinator for a service call."""
	domain_data = hass.data.get(DOMAIN, {})
	if entry_id:
		coordinator = domain_data.get(entry_id)
		if coordinator is None:
			raise ValueError(f"Unknown config entry_id: {entry_id}")
		return coordinator

	# hass.data[DOMAIN] is shared with several non-coordinator entries —
	# "_services_registered" / "_remote_services_registered" markers,
	# relay_client's "_relays" registry, services_remote's "_pending_link"
	# map — so counting the dict directly always overcounts. Filtering by
	# name would need updating every time a new one is added (and already
	# missed two live); filtering by type is correct regardless of what
	# else ever gets stashed in this dict.
	coordinators = {
		k: v for k, v in domain_data.items() if isinstance(v, VomeSyncCoordinator)
	}
	if len(coordinators) == 1:
		return next(iter(coordinators.values()))

	raise ValueError("Multiple VomeSync entries found; provide entry_id in service data")


def _register_http_views(hass: HomeAssistant) -> None:
	"""HTTP views the portal health check calls. Idempotent."""
	if hass.data.setdefault(DOMAIN, {}).get("_http_views"):
		return
	from .recorder_counts import async_register_view

	if async_register_view(hass):
		hass.data[DOMAIN]["_http_views"] = True


def _register_services(hass: HomeAssistant) -> None:
	"""Register integration services (idempotent)."""
	# Only register once per HA instance
	if hass.data.setdefault(DOMAIN, {}).get("_services_registered"):
		return
	hass.data[DOMAIN]["_services_registered"] = True
	
	from .services_remote import _guard, async_register_admin

	async def _svc_create_switch(call) -> ServiceResponse:
		entry_id = call.data.get("entry_id")
		coordinator = _get_coordinator_for_service(hass, entry_id)
		uid = await coordinator.create_switch(
			name=call.data["name"],
			description=call.data.get("description", ""),
			location=call.data.get("location", ""),
			category=call.data.get("category", "Other"),
			publicize=call.data.get("publicize", False),
			link=call.data.get("link", ""),
			icon_url=call.data.get("icon_url") or None,
			banner_url=call.data.get("banner_url") or None,
			captcha_token=call.data.get("captcha_token", ""),
		)
		if not uid:
			raise ValueError("Failed to create switch")
		return {"uid": uid}

	async def _svc_subscribe_switch(call) -> ServiceResponse:
		entry_id = call.data.get("entry_id")
		coordinator = _get_coordinator_for_service(hass, entry_id)
		uid = call.data["uid"]
		ok = await coordinator.subscribe_to_switch(uid)
		if not ok:
			raise ValueError("Failed to subscribe to switch (UID not found or API error)")
		return {"uid": uid}

	async def _svc_delete_switch(call) -> ServiceResponse:
		entry_id = call.data.get("entry_id")
		coordinator = _get_coordinator_for_service(hass, entry_id)
		uid = call.data["uid"]
		if not coordinator.is_switch_owner(uid):
			raise ValueError("Only owners can delete switches")
		ok = await coordinator.delete_switch(uid)
		if not ok:
			raise ValueError("Failed to delete switch")
		return {"uid": uid}

	async def _svc_list_switches(call) -> ServiceResponse:
		entry_id = call.data.get("entry_id")
		coordinator = _get_coordinator_for_service(hass, entry_id)
		# Owned + subscribed are kept in separate dicts on the coordinator
		# (never overlapping uids); merge for a single panel-friendly list.
		combined = {**(coordinator.switches or {}), **(coordinator.subscriptions or {})}
		# Round-trip through JSON so anything non-serialisable (there shouldn't
		# be, but the dict is built up over time from API responses) can't
		# make the service response itself fail to encode.
		switches = json.loads(json.dumps(combined, default=str))
		return {"switches": switches}

	async def _svc_forget_switch(call) -> ServiceResponse:
		entry_id = call.data.get("entry_id")
		coordinator = _get_coordinator_for_service(hass, entry_id)
		uid = call.data["uid"]
		ok = await coordinator.forget_switch(uid)
		if not ok:
			raise ValueError("Unknown switch (already removed?)")
		return {"uid": uid}

	async_register_admin(
		hass,
		"create_switch",
		_guard(_svc_create_switch),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("name"): cv.string,
			vol.Optional("description", default=""): cv.string,
			vol.Optional("location", default=""): cv.string,
			vol.Optional("category", default="Other"): cv.string,
			vol.Optional("publicize", default=False): cv.boolean,
			vol.Optional("link", default=""): cv.string,
			vol.Optional("icon_url", default=""): cv.string,
			vol.Optional("banner_url", default=""): cv.string,
			vol.Optional("captcha_token", default=""): cv.string,
		}),
		# ONLY (not OPTIONAL): the panel calls these over REST with
		# ?return_response and always consumes the returned dict — an
		# OPTIONAL service invoked that way is rejected as a bare "400: Bad
		# Request" with the message stripped. See services_remote.py's
		# get_remote_status/set_forward_ui for the same precedent.
		supports_response=SupportsResponse.ONLY,
	)

	async_register_admin(
		hass,
		"subscribe_switch",
		_guard(_svc_subscribe_switch),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("uid"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	async_register_admin(
		hass,
		"delete_switch",
		_guard(_svc_delete_switch),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("uid"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	async_register_admin(
		hass,
		"list_switches",
		_guard(_svc_list_switches),
		schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
		supports_response=SupportsResponse.ONLY,
	)

	async_register_admin(
		hass,
		"forget_switch",
		_guard(_svc_forget_switch),
		schema=vol.Schema({
			vol.Optional("entry_id"): cv.string,
			vol.Required("uid"): cv.string,
		}),
		supports_response=SupportsResponse.ONLY,
	)

	# Notes, properties, commerce, payments and rewards (docs/SWITCH_EXTRAS.md).
	from .services_extras import async_register_extras_services
	async_register_extras_services(hass)

	from .services_remote import async_register_remote_services
	async_register_remote_services(hass)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
	"""Unload a config entry."""
	_LOGGER.info("Unloading VomeSync integration")
	
	# Stop the relay (if any) before tearing down platforms.
	await async_stop_relay(hass, entry)
	from .ice_servers import async_stop_ice_servers
	await async_stop_ice_servers(hass, entry)
	from .e2e_remote import async_stop_e2e
	await async_stop_e2e(hass, entry)
	from .trial_clock import async_stop as async_stop_trial_clock
	async_stop_trial_clock(hass, entry)

	# Unload platforms
	loaded = hass.data.get(_LOADED_PLATFORMS, {}).pop(entry.entry_id, PLATFORMS)
	unload_ok = await hass.config_entries.async_unload_platforms(entry, loaded)
	
	if unload_ok:
		# Clean up coordinator
		coordinator = hass.data[DOMAIN].pop(entry.entry_id)
		await coordinator.async_shutdown()
	
	return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
	"""Reload config entry."""
	await async_unload_entry(hass, entry)
	await async_setup_entry(hass, entry)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device_entry) -> bool:
	"""Let a user delete one switch's device from Settings -> Devices & Services.

	Each switch (owned or subscribed) gets its own HA device, keyed by
	``(DOMAIN, uid)``. Deleting it here is always a *local* forget — the
	ordinary, safe action most integrations offer, matching what a user
	expects "delete the entity" to do. It never calls the server, so it
	never affects the switch for anyone else subscribed, or the switch
	itself if you're the owner (owners use the explicit "Delete switch"
	action in the app/service to actually remove it for everyone).
	"""
	uid = None
	for domain, value in device_entry.identifiers:
		if domain == DOMAIN and isinstance(value, str):
			uid = value
			break
	if uid is None:
		return True  # not one of our switch devices; nothing to guard

	coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
	if coordinator is not None:
		await coordinator.forget_switch(uid)
	return True
