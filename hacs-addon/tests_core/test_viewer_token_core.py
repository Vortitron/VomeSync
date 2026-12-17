# flake8: noqa
"""vomesync/viewer_token against a real Core: a read-only system user, a
token that lives minutes, admin-only, and enough to load a dashboard."""
import time

import jwt
import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY
from homeassistant.setup import async_setup_component

from custom_components.vomesync import viewer_token as vt


@pytest.fixture
async def registered(hass):
	assert await async_setup_component(hass, "websocket_api", {})
	vt.async_register_viewer_token(hass)
	return hass


async def _ask(client, msg_id=1):
	await client.send_json({"id": msg_id, "type": vt.WS_TYPE})
	return await client.receive_json()


async def test_admin_gets_a_short_read_only_token(registered, hass, hass_ws_client):
	client = await hass_ws_client(hass)
	msg = await _ask(client)
	assert msg["success"], msg
	result = msg["result"]
	assert result["expires_in"] == 300
	assert result["group"] == GROUP_ID_READ_ONLY

	claims = jwt.decode(result["access_token"], options={"verify_signature": False})
	assert claims["exp"] - claims["iat"] == 300
	assert claims["exp"] <= time.time() + 301

	refresh = hass.auth.async_validate_access_token(result["access_token"])
	assert refresh is not None
	user = refresh.user
	assert user.system_generated
	assert not user.is_admin
	assert [g.id for g in user.groups] == [GROUP_ID_READ_ONLY]
	assert user.name == vt.VIEWER_USER_NAME


async def test_user_and_refresh_token_are_reused(registered, hass, hass_ws_client):
	client = await hass_ws_client(hass)
	first = (await _ask(client, 1))["result"]
	second = (await _ask(client, 2))["result"]
	assert first["user_id"] == second["user_id"]
	viewers = [u for u in await hass.auth.async_get_users() if u.name == vt.VIEWER_USER_NAME]
	assert len(viewers) == 1
	assert len(viewers[0].refresh_tokens) == 1


async def test_non_admin_is_refused(registered, hass, hass_ws_client, hass_read_only_access_token):
	client = await hass_ws_client(hass, hass_read_only_access_token)
	msg = await _ask(client)
	assert not msg["success"]
	assert msg["error"]["code"] == "unauthorized"
	assert not [u for u in await hass.auth.async_get_users() if u.name == vt.VIEWER_USER_NAME]


async def test_an_admin_viewer_is_put_back_in_read_only(registered, hass):
	user = await vt.async_get_viewer_user(hass)
	await hass.auth.async_update_user(user, group_ids=[GROUP_ID_ADMIN])
	assert user.is_admin
	result = await vt.async_issue_viewer_token(hass)
	refreshed = hass.auth.async_validate_access_token(result["access_token"])
	assert not refreshed.user.is_admin
	assert [g.id for g in refreshed.user.groups] == [GROUP_ID_READ_ONLY]


async def test_a_switched_off_viewer_is_refused(registered, hass, hass_ws_client):
	user = await vt.async_get_viewer_user(hass)
	await hass.auth.async_update_user(user, is_active=False)
	client = await hass_ws_client(hass)
	msg = await _ask(client)
	assert not msg["success"]
	assert msg["error"]["code"] == "not_allowed"


async def test_a_longer_lived_token_is_removed(registered, hass):
	from datetime import timedelta
	user = await vt.async_get_viewer_user(hass)
	stray = await hass.auth.async_create_refresh_token(
		user, client_name="by hand", access_token_expiration=timedelta(days=3650)
	)
	result = await vt.async_issue_viewer_token(hass)
	assert hass.auth.async_get_refresh_token(stray.id) is None
	assert hass.auth.async_validate_access_token(result["access_token"]) is not None


async def test_storage_lost_reuses_the_user(registered, hass):
	first = await vt.async_get_viewer_user(hass)
	await vt._store(hass).async_remove()
	second = await vt.async_get_viewer_user(hass)
	assert first.id == second.id


async def test_the_viewer_can_load_a_dashboard_but_not_act(registered, hass, hass_ws_client):
	"""What the frontend needs for a dashboard, as the viewer, and that it
	cannot change anything: the read-only group is enough, nothing wider.
	(The frontend component itself, get_panels and themes, needs the
	hass_frontend package, which the test venv does not have; those
	commands carry no admin check.)"""
	assert await async_setup_component(hass, "lovelace", {})
	assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"kitchen": {"initial": True}}})
	token = (await vt.async_issue_viewer_token(hass))["access_token"]
	client = await hass_ws_client(hass, token)

	reads = [
		{"type": "auth/current_user"},
		{"type": "get_states"},
		{"type": "get_config"},
		{"type": "lovelace/resources"},
		{"type": "lovelace/dashboards/list"},
	]
	for i, cmd in enumerate(reads, start=1):
		await client.send_json({"id": i, **cmd})
		msg = await client.receive_json()
		assert msg["success"], (cmd, msg)
		if cmd["type"] == "get_states":
			assert any(s["entity_id"] == "input_boolean.kitchen" for s in msg["result"])
		if cmd["type"] == "auth/current_user":
			assert msg["result"]["is_admin"] is False

	# lovelace/config: the default dashboard has no saved config in a fresh
	# home ("config_not_found"), which the frontend answers with a generated
	# one -- not a permission error.
	await client.send_json({"id": 50, "type": "lovelace/config"})
	msg = await client.receive_json()
	assert msg["success"] or msg["error"]["code"] == "config_not_found", msg

	await client.send_json({
		"id": 60, "type": "call_service", "domain": "input_boolean", "service": "turn_off",
		"target": {"entity_id": "input_boolean.kitchen"},
	})
	msg = await client.receive_json()
	assert not msg["success"]
	# Core reports an entity it may not touch as home_assistant_error
	# "Unauthorized" here, not the "unauthorized" code.
	assert msg["error"]["message"] == "Unauthorized", msg
	assert hass.states.get("input_boolean.kitchen").state == "on"

	await client.send_json({"id": 61, "type": "lovelace/config/save", "config": {"views": []}})
	msg = await client.receive_json()
	assert not msg["success"]
	assert msg["error"]["code"] == "unauthorized"

	# And it cannot mint itself anything.
	await client.send_json({"id": 62, "type": vt.WS_TYPE})
	msg = await client.receive_json()
	assert not msg["success"]
