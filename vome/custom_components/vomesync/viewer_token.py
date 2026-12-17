"""A short-lived, read-only Home Assistant login for Vome's dashboard renderer.

Vome can show an agent what a dashboard looks like by opening it in a
headless browser on Vome's side. That browser must never be signed in as
the owner: the owner's login gets past every tick on a Vome key. So the
renderer asks this home for a login of its own:

* a **system user** ("Vome viewer") in Home Assistant's own **read-only**
  group, created once and reused. It cannot call services, change settings
  or open admin-only dashboards. Home Assistant hides system users from the
  Users page, the same as its Supervisor and Cloud users;
* one **system refresh token** for it whose access tokens live for
  :data:`ACCESS_TOKEN_LIFETIME` (minutes, not the usual half hour). A system
  token cannot be refreshed by a browser, so a token that leaks dies on its
  own.

``vomesync/viewer_token`` is admin-only: only the Vome broker (which reaches
Home Assistant as the owner) or an administrator can ask for one. Vome's
portal refuses the command to every API key; it sends it only itself, once
per screenshot, and never stores the answer.

Every call re-checks the user: if someone has made it an administrator or
switched it off, it is put back into the read-only group, or refused.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Optional

import voluptuous as vol
from homeassistant.auth.const import GROUP_ID_READ_ONLY
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

WS_TYPE = "vomesync/viewer_token"
VIEWER_USER_NAME = "Vome viewer"
VIEWER_TOKEN_CLIENT_NAME = "Vome dashboard screenshots"
# Long enough for one render (the renderer gives up after 30 s) with room
# for a slow home; short enough that a copy is useless by the time anyone
# could do anything with it.
ACCESS_TOKEN_LIFETIME = timedelta(minutes=5)

_STORE_KEY = f"{DOMAIN}.viewer"
_STORE_VERSION = 1
_DATA_KEY = "_viewer_token"


class ViewerTokenError(Exception):
	"""The viewer login could not be issued."""


def _store(hass: HomeAssistant) -> Store:
	data = hass.data.setdefault(DOMAIN, {})
	store = data.get(f"{_DATA_KEY}_store")
	if store is None:
		store = Store(hass, _STORE_VERSION, _STORE_KEY)
		data[f"{_DATA_KEY}_store"] = store
	return store


def _looks_like_ours(user) -> bool:
	return bool(user and user.system_generated and user.name == VIEWER_USER_NAME)


async def _find_user(hass: HomeAssistant):
	"""The viewer user we made before, or None."""
	saved = await _store(hass).async_load() or {}
	user_id = saved.get("user_id") if isinstance(saved, dict) else None
	if user_id:
		user = await hass.auth.async_get_user(user_id)
		if _looks_like_ours(user):
			return user
	# Storage lost (restored backup, deleted file): reuse the one we made
	# rather than leave a second "Vome viewer" behind.
	for user in await hass.auth.async_get_users():
		if _looks_like_ours(user):
			await _store(hass).async_save({"user_id": user.id})
			return user
	return None


async def async_get_viewer_user(hass: HomeAssistant):
	"""The read-only system user, created on first use and kept read-only."""
	user = await _find_user(hass)
	if user is None:
		user = await hass.auth.async_create_system_user(
			VIEWER_USER_NAME, group_ids=[GROUP_ID_READ_ONLY]
		)
		await _store(hass).async_save({"user_id": user.id})
		_LOGGER.info("Created the read-only '%s' user for dashboard screenshots", VIEWER_USER_NAME)
		return user
	if not user.is_active:
		# Someone switched it off on purpose. Respect that.
		raise ViewerTokenError(
			f"The '{VIEWER_USER_NAME}' user in this Home Assistant is switched off, "
			"so Vome cannot render its dashboards."
		)
	group_ids = [group.id for group in user.groups]
	if group_ids != [GROUP_ID_READ_ONLY] or user.is_admin:
		await hass.auth.async_update_user(user, group_ids=[GROUP_ID_READ_ONLY])
		_LOGGER.warning(
			"The '%s' user had been moved out of the read-only group (%s); put it back",
			VIEWER_USER_NAME, ", ".join(group_ids) or "no group",
		)
	return user


def _refresh_token_for(hass: HomeAssistant, user):
	"""The one short-lived refresh token, minus any that do not match."""
	keep = None
	for token in list(user.refresh_tokens.values()):
		if (
			keep is None
			and token.client_name == VIEWER_TOKEN_CLIENT_NAME
			and token.access_token_expiration == ACCESS_TOKEN_LIFETIME
		):
			keep = token
			continue
		# A token with another lifetime or name (an older release, or one
		# somebody made by hand) would outlive what this module promises.
		hass.auth.async_remove_refresh_token(token)
	return keep


async def async_issue_viewer_token(hass: HomeAssistant) -> dict[str, Any]:
	"""A fresh access token for the viewer user, and how long it lasts."""
	user = await async_get_viewer_user(hass)
	refresh = _refresh_token_for(hass, user)
	if refresh is None:
		refresh = await hass.auth.async_create_refresh_token(
			user,
			client_name=VIEWER_TOKEN_CLIENT_NAME,
			access_token_expiration=ACCESS_TOKEN_LIFETIME,
		)
	return {
		"access_token": hass.auth.async_create_access_token(refresh),
		"token_type": "Bearer",
		"expires_in": int(ACCESS_TOKEN_LIFETIME.total_seconds()),
		"user_id": user.id,
		"user_name": user.name,
		"group": GROUP_ID_READ_ONLY,
	}


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): WS_TYPE})
@websocket_api.async_response
async def _ws_viewer_token(hass: HomeAssistant, connection, msg: dict) -> None:
	try:
		result = await async_issue_viewer_token(hass)
	except ViewerTokenError as exc:
		connection.send_error(msg["id"], "not_allowed", str(exc))
		return
	connection.send_result(msg["id"], result)


@callback
def async_register_viewer_token(hass: HomeAssistant) -> Optional[bool]:
	"""Register ``vomesync/viewer_token`` once per Home Assistant."""
	data = hass.data.setdefault(DOMAIN, {})
	if data.get(_DATA_KEY):
		return False
	websocket_api.async_register_command(hass, _ws_viewer_token)
	data[_DATA_KEY] = True
	return True
