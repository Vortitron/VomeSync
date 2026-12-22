"""The AI tools other integrations offer, for an agent that uses Vome's MCP server.

An integration can give Home Assistant's assistants tools of its own: KNX its
bus and project, Spook its clean-ups. Home Assistant has no command that calls
one, so without this they are only within reach of a conversation agent.

``vomesync/llm_tools/list`` names the tool sets, one set's tools, or one tool
with its parameters. ``vomesync/llm_tools/call`` runs one, as the user the
command came from.

**Only an integration's own tools.** A key on vome.io is held to its ticks by
the portal, which reads each command before the home gets it. Home Assistant's
built-in tools do the same things as those commands (one runs any action), so
handing them out here would be a way round every tick. A tool counts only when
the class behind it is part of a custom integration, or of the integration
whose tool set it is in; what a tool says about itself is not asked. Also left
out: connected MCP servers and ha-mcp (servers with rules of their own, which
an AI app connects to directly) and Vome's own tools.

What is left still acts inside Home Assistant, where the portal cannot see it,
so ``call`` needs the key's own tick (``ha:tools``), checked by the portal.
A tool that does not say it is harmless is not run until ``confirm`` is sent.

Admin only, like every other Vome command.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

LIST_COMMAND = "vomesync/llm_tools/list"
CALL_COMMAND = "vomesync/llm_tools/call"

# Home Assistant's own tool sets. Integrations add to these as well as
# registering sets of their own, so they are looked through, not skipped.
CORE_API_IDS = frozenset({"assist", "homeassistant"})
_LEFT_OUT = {
	DOMAIN: "Vome's own tools: the AI app already has them, under this key's permissions.",
	"mcp": "Another MCP server: connect the AI app to it directly.",
	"ha_mcp_tools": "ha-mcp's own tools: connect the AI app to ha-mcp directly.",
}
_CUSTOM = "custom_components."
_BUILT_IN = "homeassistant.components."

# Shorter than the portal waits (30 s), so the answer is ours to word.
CALL_WAIT = 25
MAX_RESULT_CHARS = 200_000
MAX_INSTRUCTIONS_CHARS = 4_000
MAX_LISTED_DESCRIPTION = 300


class _Refused(Exception):
	"""Not done, with the WebSocket error code to answer with."""

	def __init__(self, code: str, message: str) -> None:
		super().__init__(message)
		self.code = code


def _domain(cls: type) -> str | None:
	"""The integration a class is part of, by where its code is."""
	for prefix in (_CUSTOM, _BUILT_IN):
		if cls.__module__.startswith(prefix):
			return cls.__module__[len(prefix):].partition(".")[0]
	return None


def _unwrap(tool):
	"""The tool inside Core's namespace wrapper (sets merged from several)."""
	from homeassistant.helpers import llm

	wrapper = getattr(llm, "NamespacedTool", None)
	while wrapper is not None and isinstance(tool, wrapper):
		tool = tool.tool
	return tool


def _why_left_out(api) -> str | None:
	"""Why a whole tool set is not offered, or None when it is."""
	domain = _domain(type(api))
	if domain in _LEFT_OUT:
		return _LEFT_OUT[domain]
	for prefix, why in _LEFT_OUT.items():
		if api.id == prefix or api.id.startswith(f"{prefix}-"):
			return why
	return None


def _is_own(api, tool) -> bool:
	"""Whether ``tool`` is an integration's own (see the module docstring)."""
	cls = type(_unwrap(tool))
	domain = _domain(cls)
	if domain is None or domain in _LEFT_OUT:
		return False
	if cls.__module__.startswith(_CUSTOM):
		return True
	return api.id not in CORE_API_IDS and domain == _domain(type(api))


def _context(hass: HomeAssistant, context):
	"""Core's ``LLMContext`` for this user, whichever fields this Core has."""
	from homeassistant.helpers import llm

	values = {
		"platform": DOMAIN,
		"context": context,
		"language": hass.config.language,
		"assistant": "conversation",
		"device_id": None,
		"user_prompt": None,
	}
	known = {field.name for field in dataclasses.fields(llm.LLMContext)}
	return llm.LLMContext(**{k: v for k, v in values.items() if k in known})


async def _open(hass: HomeAssistant, api_id: str, context):
	"""``(instance, own tools, how many are left out)`` for one tool set."""
	from homeassistant.helpers import llm

	api = next((a for a in llm.async_get_apis(hass) if a.id == api_id), None)
	if api is None:
		raise _Refused("not_found", f"This home has no AI tool set called {api_id!r}.")
	if why := _why_left_out(api):
		raise _Refused("not_allowed", f"{api_id!r} is not available here. {why}")
	try:
		instance = await llm.async_get_api(hass, api_id, _context(hass, context))
	except Exception as err:  # noqa: BLE001 - another integration's code
		_LOGGER.debug("AI tool set %s failed to open", api_id, exc_info=True)
		raise _Refused(
			"home_assistant_error", f"{api.name} could not list its tools: {_words(err)}") from err
	own = [tool for tool in instance.tools if _is_own(api, tool)]
	return instance, own, len(instance.tools) - len(own)


def _words(err: Exception) -> str:
	text = str(err)
	return f"{type(err).__name__}: {text}" if text else type(err).__name__


def _behaviour(tool) -> dict:
	"""What the tool says it does. One that says nothing, or a Core too old to
	ask, gets Home Assistant's own least-safe default."""
	notes = getattr(tool, "annotations", None)
	return {
		"read_only": bool(getattr(notes, "read_only", False)),
		"destructive": bool(getattr(notes, "destructive", True)),
	}


def _row(tool, *, full: bool = False) -> dict:
	text = tool.description or ""
	if not full and len(text) > MAX_LISTED_DESCRIPTION:
		text = text[:MAX_LISTED_DESCRIPTION].rstrip() + "…"
	return {
		"name": tool.name,
		"title": getattr(tool, "title", None),
		"integration": _domain(type(_unwrap(tool))),
		"description": text,
		**_behaviour(tool),
	}


def _parameters(tool, serializer):
	"""The tool's parameters as JSON Schema, or None if they have no such form."""
	from homeassistant.helpers import llm

	serializer = serializer or getattr(llm, "selector_serializer", None)
	try:
		try:
			from probatio import to_openapi as convert
		except ImportError:
			from voluptuous_openapi import convert
		return _plain(convert(tool.parameters, custom_serializer=serializer))
	except Exception:  # noqa: BLE001 - a schema with no JSON form
		_LOGGER.debug("No JSON schema for AI tool %s", tool.name, exc_info=True)
		return None


def _plain(value):
	"""``value`` as JSON can carry it; anything else as its text."""
	return json.loads(json.dumps(value, default=str))


async def async_list(hass: HomeAssistant, context, api_id=None, tool_name=None) -> dict:
	"""The tool sets, one set's tools, or one tool with its parameters."""
	try:
		from homeassistant.helpers import llm
	except ImportError:
		return {"apis": [], "left_out": []}

	if api_id is None:
		apis, left_out = [], []
		for api in llm.async_get_apis(hass):
			if why := _why_left_out(api):
				left_out.append({"id": api.id, "name": api.name, "why": why})
				continue
			row = {"id": api.id, "name": api.name}
			try:
				_instance, own, others = await _open(hass, api.id, context)
			except _Refused as err:
				apis.append({**row, "error": str(err)})
				continue
			if own:
				apis.append({**row, "tools": len(own)})
			elif others:
				left_out.append({
					**row, "why": "Home Assistant's built-in tools: use this server's named "
					              "tools, which follow this key's permissions."})
		return {"apis": apis, "left_out": left_out}

	instance, own, others = await _open(hass, api_id, context)
	if tool_name is not None:
		tool = _find(api_id, instance, own, tool_name)
		return {"api": api_id, "tool": {
			**_row(tool, full=True),
			"parameters": _parameters(tool, getattr(instance, "custom_serializer", None)),
		}}
	reply = {"api": api_id, "tools": [_row(tool) for tool in own], "built_in_left_out": others}
	# Core's own prompt is about Core's own tools, which are not offered here.
	if api_id not in CORE_API_IDS and instance.api_prompt:
		reply["instructions"] = instance.api_prompt[:MAX_INSTRUCTIONS_CHARS]
	return reply


def _find(api_id: str, instance, own: list, name: str):
	for tool in own:
		if tool.name == name:
			return tool
	if any(tool.name == name for tool in instance.tools):
		raise _Refused(
			"not_allowed",
			f"{name!r} is one of Home Assistant's built-in AI tools, which are not run this way: "
			"use this server's named tools, which follow this key's permissions.")
	raise _Refused("not_found", f"{api_id!r} has no tool called {name!r}.")


async def async_call(
	hass: HomeAssistant, context, api_id: str, tool_name: str, args: dict, confirm: bool = False,
) -> dict:
	"""Run one tool. ``status`` in the reply says what happened:

	``done``, with the tool's answer in ``data`` and ``error`` true when the
	tool says it failed; ``raised``, with what went wrong; ``needs_confirm``,
	nothing run; ``running``, still going when we stopped waiting.
	"""
	from homeassistant.helpers import llm

	instance, own, _others = await _open(hass, api_id, context)
	tool = _find(api_id, instance, own, tool_name)
	row = _row(tool, full=True)
	if row["destructive"] and not row["read_only"] and not confirm:
		return {"status": "needs_confirm", "tool": row}
	# Core looks a tool up by name, first match: leave it only this one.
	instance.tools = [tool]

	async def _run() -> dict:
		try:
			result = await instance.async_call_tool(
				llm.ToolInput(tool_name=tool_name, tool_args=args))
		except Exception as err:  # noqa: BLE001 - another integration's code
			_LOGGER.debug("AI tool %s/%s raised", api_id, tool_name, exc_info=True)
			return {"status": "raised", "error": _words(err)}
		# A plain dict before Home Assistant 2026.10.
		data = result if isinstance(result, dict) else result.data
		return {"status": "done", "error": bool(getattr(result, "error", False)), **_sized(data)}

	# Not cancelled when we stop waiting: half a change is worse than a late one.
	task = hass.async_create_background_task(_run(), f"vomesync ai tool {api_id}/{tool_name}")
	done, _pending = await asyncio.wait({task}, timeout=CALL_WAIT)
	if not done:
		return {"status": "running", "waited": CALL_WAIT}
	return task.result()


def _sized(data) -> dict:
	"""The answer, or the start of it as text when it is too long to send."""
	text = json.dumps(data, default=str, ensure_ascii=False)
	if len(text) > MAX_RESULT_CHARS:
		return {"data": text[:MAX_RESULT_CHARS], "truncated": True, "length": len(text)}
	return {"data": json.loads(text)}


@websocket_api.require_admin
@websocket_api.websocket_command({
	vol.Required("type"): LIST_COMMAND,
	vol.Optional("api"): str,
	vol.Optional("tool"): str,
})
@websocket_api.async_response
async def _ws_list(hass: HomeAssistant, connection, msg) -> None:
	if "tool" in msg and "api" not in msg:
		connection.send_error(msg["id"], "invalid_format", "'tool' needs 'api' as well.")
		return
	try:
		reply = await async_list(
			hass, connection.context(msg), msg.get("api"), msg.get("tool"))
	except _Refused as err:
		connection.send_error(msg["id"], err.code, str(err))
		return
	connection.send_result(msg["id"], reply)


@websocket_api.require_admin
@websocket_api.websocket_command({
	vol.Required("type"): CALL_COMMAND,
	vol.Required("api"): str,
	vol.Required("tool"): str,
	vol.Optional("args"): dict,
	vol.Optional("confirm"): bool,
})
@websocket_api.async_response
async def _ws_call(hass: HomeAssistant, connection, msg) -> None:
	try:
		reply = await async_call(
			hass, connection.context(msg), msg["api"], msg["tool"],
			msg.get("args") or {}, msg.get("confirm", False))
	except _Refused as err:
		connection.send_error(msg["id"], err.code, str(err))
		return
	connection.send_result(msg["id"], reply)


@callback
def async_register_llm_tools(hass: HomeAssistant) -> None:
	"""Register both commands once per ``hass``; nothing on a Core without LLM APIs."""
	data = hass.data.setdefault(DOMAIN, {})
	if data.get("_llm_tools_registered"):
		return
	try:
		from homeassistant.helpers import llm  # noqa: F401
	except ImportError:
		return
	data["_llm_tools_registered"] = True
	websocket_api.async_register_command(hass, _ws_list)
	websocket_api.async_register_command(hass, _ws_call)
