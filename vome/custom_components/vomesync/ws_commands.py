"""WebSocket commands the Vome integration adds to Home Assistant.

``vomesync/ws_commands/list`` answers with the WebSocket command types this
Home Assistant has registered: Core's, and every integration's. An agent
using Vome's MCP server can then see what the home accepts before it sends
a command, instead of guessing from a list written for another release.

Names only. The schemas are voluptuous objects with no stable JSON form, and
the names are what an agent needs to choose a command and to know (from the
Vome portal's rules) whether it will need the Configure tick.

Admin only, like every other Vome action: it says which integrations are
installed, which is the owner's business.
"""
from __future__ import annotations

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

LIST_COMMAND = "vomesync/ws_commands/list"


def registered_command_types(hass: HomeAssistant) -> list[str]:
	"""Every WebSocket command type registered on ``hass``, sorted."""
	handlers = hass.data.get(websocket_api.DOMAIN) or {}
	return sorted(str(name) for name in handlers)


@websocket_api.require_admin
@websocket_api.websocket_command({"type": LIST_COMMAND})
@callback
def _ws_list_commands(hass: HomeAssistant, connection, msg) -> None:
	connection.send_result(msg["id"], {"commands": registered_command_types(hass)})


@callback
def async_register_ws_commands(hass: HomeAssistant) -> None:
	"""Register Vome's WebSocket commands once per ``hass``."""
	data = hass.data.setdefault(DOMAIN, {})
	if data.get("_ws_commands_registered"):
		return
	data["_ws_commands_registered"] = True
	websocket_api.async_register_command(hass, _ws_list_commands)
