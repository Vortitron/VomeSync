# flake8: noqa
"""``vomesync/ws_commands/list`` on a real Core: an admin gets the sorted
names of every WebSocket command the home has registered, Vome's own
included; anyone else is refused."""
from homeassistant.setup import async_setup_component

from custom_components.vomesync import ws_commands


async def test_an_admin_gets_every_registered_command_sorted(hass, hass_ws_client):
	assert await async_setup_component(hass, "websocket_api", {})
	ws_commands.async_register_ws_commands(hass)
	client = await hass_ws_client(hass)

	await client.send_json_auto_id({"type": "vomesync/ws_commands/list"})
	reply = await client.receive_json()

	assert reply["success"], reply
	commands = reply["result"]["commands"]
	assert commands == sorted(commands)
	assert "vomesync/ws_commands/list" in commands
	# Core's own commands are there too, not just Vome's.
	assert "get_states" in commands and "call_service" in commands


async def test_registering_twice_is_harmless(hass):
	assert await async_setup_component(hass, "websocket_api", {})
	ws_commands.async_register_ws_commands(hass)
	ws_commands.async_register_ws_commands(hass)
	assert ws_commands.registered_command_types(hass).count("vomesync/ws_commands/list") == 1


async def test_a_user_who_is_not_an_admin_is_refused(hass, hass_ws_client, hass_admin_user):
	assert await async_setup_component(hass, "websocket_api", {})
	ws_commands.async_register_ws_commands(hass)
	hass_admin_user.groups = []
	client = await hass_ws_client(hass)

	await client.send_json_auto_id({"type": "vomesync/ws_commands/list"})
	reply = await client.receive_json()

	assert not reply["success"]
	assert reply["error"]["code"] == "unauthorized"
