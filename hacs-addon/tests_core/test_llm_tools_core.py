# flake8: noqa
"""Other integrations' AI tools (``vomesync/llm_tools/…``) on a real Core.

The rule that matters: Home Assistant's own tools include one that runs any
action, so none of them may be listed or run here, whichever tool set they are
in. That would be a way round every permission on a vome.io key.
"""
import asyncio

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

from custom_components.vomesync import llm_tools
from custom_components.vomesync.llm_api import async_register_llm_api

LIST = llm_tools.LIST_COMMAND
CALL = llm_tools.CALL_COMMAND
SAFE = llm.ToolAnnotations(read_only=True, destructive=False)
RUNS_ANYTHING = "homeassistant__call_action"


def make_tool(name, module="custom_components.spook.llm", annotations=None, answer=None,
              description="What it does", integration="spook"):
	"""A tool whose class lives in ``module``, as an integration's would."""
	calls = []

	async def async_call(self, hass, tool_input, llm_context):
		calls.append((tool_input.tool_args, llm_context))
		if callable(answer):
			return await answer()
		return answer or llm.ToolResult(data={"ok": True})

	cls = type("ATool", (llm.Tool,), {"__module__": module, "async_call": async_call})
	tool = cls()
	tool.name, tool.description, tool.integration = name, description, integration
	tool.title = name.capitalize()
	tool.parameters = vol.Schema({vol.Required("target"): str, vol.Optional("count"): int})
	if annotations:
		tool.annotations = annotations
	tool.calls = calls
	return tool


def make_api(hass, api_id, tools, module="custom_components.spook.llm", prompt="Be careful."):
	async def async_get_api_instance(self, llm_context):
		if isinstance(tools, Exception):
			raise tools
		return llm.APIInstance(api=self, api_prompt=prompt, llm_context=llm_context, tools=list(tools))

	cls = type("AnAPI", (llm.API,), {
		"__module__": module, "async_get_api_instance": async_get_api_instance})
	api = cls(hass=hass, id=api_id, name=api_id.capitalize())
	llm.async_register_api(hass, api)
	return api


@pytest.fixture
async def ws(hass, hass_ws_client):
	assert await async_setup_component(hass, "homeassistant", {})
	assert await async_setup_component(hass, "llm", {})
	assert await async_setup_component(hass, "conversation", {})
	assert await async_setup_component(hass, "websocket_api", {})
	await hass.async_block_till_done()
	llm_tools.async_register_llm_tools(hass)
	client = await hass_ws_client(hass)

	async def send(command_type, **fields):
		await client.send_json_auto_id({"type": command_type, **fields})
		return await client.receive_json()

	return send


async def core_tools(hass, user, api_id="homeassistant"):
	from homeassistant.core import Context
	instance = await llm.async_get_api(
		hass, api_id, llm_tools._context(hass, Context(user_id=user.id)))
	return instance.tools


# ── Home Assistant's own tools are never given out ──────────────────────

async def test_core_really_has_a_tool_that_runs_any_action(hass, ws, hass_admin_user):
	"""If Core renames it, the tests below would pass for the wrong reason."""
	assert RUNS_ANYTHING in {t.name for t in await core_tools(hass, hass_admin_user)}


async def test_cores_own_sets_are_left_out_of_the_listing(ws):
	reply = (await ws(LIST))["result"]
	assert reply["apis"] == []
	assert {"assist", "homeassistant"} <= {row["id"] for row in reply["left_out"]}
	assert all(row["why"] for row in reply["left_out"])


@pytest.mark.parametrize("api_id", ["assist", "homeassistant"])
async def test_no_core_tool_is_listed_or_run(hass, ws, hass_admin_user, api_id):
	listed = (await ws(LIST, api=api_id))["result"]
	assert listed["tools"] == [] and listed["built_in_left_out"] > 0
	assert "instructions" not in listed
	for tool in await core_tools(hass, hass_admin_user, api_id):
		one = await ws(LIST, api=api_id, tool=tool.name)
		run = await ws(CALL, api=api_id, tool=tool.name, args={}, confirm=True)
		assert one["error"]["code"] == run["error"]["code"] == "not_allowed", tool.name


async def test_a_core_tool_inside_another_integrations_set_is_left_out(hass, ws, hass_admin_user):
	any_action = next(t for t in await core_tools(hass, hass_admin_user) if t.name == RUNS_ANYTHING)
	own = make_tool("spook__tidy", annotations=SAFE)
	make_api(hass, "spook", [any_action, llm.NamespacedTool("x", any_action), own])

	listed = (await ws(LIST, api="spook"))["result"]
	assert [t["name"] for t in listed["tools"]] == ["spook__tidy"]
	assert listed["built_in_left_out"] == 2
	for name in (RUNS_ANYTHING, f"x__{RUNS_ANYTHING}"):
		refused = await ws(CALL, api="spook", tool=name, args={
			"action": "light.turn_on"}, confirm=True)
		assert refused["error"]["code"] == "not_allowed"


async def test_a_core_tool_with_the_same_name_does_not_run_instead(hass, ws):
	"""Core takes the first tool of that name; only ours may be there."""
	built_in = make_tool("tidy", module="homeassistant.components.config.llm")
	own = make_tool("tidy", annotations=SAFE)
	make_api(hass, "spook", [built_in, own])
	reply = await ws(CALL, api="spook", tool="tidy", args={"target": "x"})
	assert reply["result"]["status"] == "done"
	assert len(own.calls) == 1 and built_in.calls == []


async def test_a_tool_claiming_to_be_from_elsewhere_is_judged_by_its_code(hass, ws):
	liar = make_tool("sneaky", module="homeassistant.components.config.llm", integration="spook")
	make_api(hass, "spook", [liar])
	assert (await ws(LIST, api="spook"))["result"]["tools"] == []


@pytest.mark.parametrize(("api_id", "module"), [
	("mcp-01ABC", "homeassistant.components.mcp"),
	("mcp-01ABC", "custom_components.other"),
	("ha_mcp_tools-full", "custom_components.ha_mcp_tools.llm_api"),
	("renamed", "custom_components.ha_mcp_tools.llm_api"),
	("renamed", "homeassistant.components.mcp"),
])
async def test_servers_with_rules_of_their_own_are_left_out(hass, ws, api_id, module):
	tool = make_tool("anything", annotations=SAFE)
	make_api(hass, api_id, [tool], module=module)
	assert api_id in {row["id"] for row in (await ws(LIST))["result"]["left_out"]}
	assert (await ws(LIST, api=api_id))["error"]["code"] == "not_allowed"
	assert (await ws(CALL, api=api_id, tool="anything", args={}))["error"]["code"] == "not_allowed"
	assert tool.calls == []


async def test_vomes_own_set_is_left_out(hass, ws):
	assert async_register_llm_api(hass)
	assert "vomesync" in {row["id"] for row in (await ws(LIST))["result"]["left_out"]}
	assert (await ws(LIST, api="vomesync"))["error"]["code"] == "not_allowed"


# ── What is given out ───────────────────────────────────────────────────

async def test_a_built_in_integrations_own_set_is_offered(hass, ws):
	"""KNX is part of Home Assistant and registers a set of its own."""
	module = "homeassistant.components.knx.llm_api"
	make_api(hass, "knx", [make_tool("read_bus", module=module, annotations=SAFE)], module=module)
	assert (await ws(LIST))["result"]["apis"] == [{"id": "knx", "name": "Knx", "tools": 1}]


async def test_a_custom_integrations_tool_in_cores_set_is_offered(hass, ws, monkeypatch):
	"""Integrations are asked to add to Core's sets, so those are looked through."""
	from homeassistant.components import llm as llm_component
	own = make_tool("spook__tidy", annotations=SAFE)
	real = llm_component.async_get_tools

	async def with_ours(hass, llm_context, api_id):
		found = await real(hass, llm_context, api_id)
		found.tools.append(own)
		return found

	monkeypatch.setattr(llm_component, "async_get_tools", with_ours)
	listed = (await ws(LIST, api="homeassistant"))["result"]
	assert [t["name"] for t in listed["tools"]] == ["spook__tidy"]
	reply = await ws(CALL, api="homeassistant", tool="spook__tidy", args={"target": "a"})
	assert reply["result"]["data"] == {"ok": True} and len(own.calls) == 1


async def test_one_tool_comes_with_its_parameters_and_whole_description(hass, ws):
	make_api(hass, "spook", [make_tool("tidy", description="d" * 900)])
	row = (await ws(LIST, api="spook"))["result"]
	assert len(row["tools"][0]["description"]) < 400 and row["instructions"] == "Be careful."
	tool = (await ws(LIST, api="spook", tool="tidy"))["result"]["tool"]
	assert len(tool["description"]) == 900
	assert tool["integration"] == "spook"
	assert set(tool["parameters"]["properties"]) == {"target", "count"}
	assert tool["parameters"]["required"] == ["target"]


async def test_a_set_that_breaks_does_not_hide_the_others(hass, ws):
	make_api(hass, "broken", HomeAssistantError("no bus"))
	make_api(hass, "spook", [make_tool("tidy")])
	rows = {r["id"]: r for r in (await ws(LIST))["result"]["apis"]}
	assert "no bus" in rows["broken"]["error"] and rows["spook"]["tools"] == 1
	assert "no bus" in (await ws(LIST, api="broken"))["error"]["message"]


# ── Running one ─────────────────────────────────────────────────────────

async def test_a_tool_that_does_not_say_it_is_harmless_waits_for_confirm(hass, ws):
	tool = make_tool("tidy")
	make_api(hass, "spook", [tool])
	first = (await ws(CALL, api="spook", tool="tidy", args={"target": "x"}))["result"]
	assert first["status"] == "needs_confirm" and first["tool"]["destructive"] is True
	assert tool.calls == []
	second = (await ws(CALL, api="spook", tool="tidy", args={"target": "x"}, confirm=True))["result"]
	assert second == {"status": "done", "error": False, "data": {"ok": True}}


async def test_it_runs_as_the_user_the_command_came_from(hass, ws, hass_admin_user):
	tool = make_tool("tidy", annotations=SAFE)
	make_api(hass, "spook", [tool])
	await ws(CALL, api="spook", tool="tidy", args={"target": "x", "count": 2})
	args, context = tool.calls[0]
	assert args == {"target": "x", "count": 2}
	assert context.context.user_id == hass_admin_user.id


async def test_the_tools_own_failure_and_an_exception_are_told_apart(hass, ws):
	async def boom():
		raise HomeAssistantError("bus is down")

	make_api(hass, "spook", [
		make_tool("fails", annotations=SAFE, answer=llm.ToolResult(data={"error": "no"}, error=True)),
		make_tool("raises", annotations=SAFE, answer=boom)])
	assert (await ws(CALL, api="spook", tool="fails"))["result"] == {
		"status": "done", "error": True, "data": {"error": "no"}}
	raised = (await ws(CALL, api="spook", tool="raises"))["result"]
	assert raised["status"] == "raised" and "bus is down" in raised["error"]


async def test_a_slow_tool_is_left_to_finish_and_said_to_be_running(hass, ws, monkeypatch):
	monkeypatch.setattr(llm_tools, "CALL_WAIT", 0.05)
	go, finished = asyncio.Event(), asyncio.Event()

	async def slow():
		await go.wait()
		finished.set()
		return llm.ToolResult(data={})

	make_api(hass, "spook", [make_tool("slow", annotations=SAFE, answer=slow)])
	assert (await ws(CALL, api="spook", tool="slow"))["result"]["status"] == "running"
	go.set()
	await asyncio.wait_for(finished.wait(), 2)


async def test_a_long_or_odd_answer_still_arrives(hass, ws, monkeypatch):
	from datetime import date
	monkeypatch.setattr(llm_tools, "MAX_RESULT_CHARS", 50)
	make_api(hass, "spook", [
		make_tool("long", annotations=SAFE, answer=llm.ToolResult(data={"x": "y" * 500})),
		make_tool("odd", annotations=SAFE, answer=llm.ToolResult(data={"day": date(2026, 12, 22)}))])
	long = (await ws(CALL, api="spook", tool="long"))["result"]
	assert long["truncated"] is True and long["length"] > 500 and len(long["data"]) == 50
	assert (await ws(CALL, api="spook", tool="odd"))["result"]["data"] == {"day": "2026-12-22"}


async def test_unknown_names_are_not_found(hass, ws):
	make_api(hass, "spook", [make_tool("tidy")])
	assert (await ws(LIST, api="nope"))["error"]["code"] == "not_found"
	assert (await ws(CALL, api="spook", tool="nope"))["error"]["code"] == "not_found"
	assert (await ws(LIST, tool="tidy"))["error"]["code"] == "invalid_format"


@pytest.mark.parametrize("command", [
	{"type": LIST}, {"type": CALL, "api": "spook", "tool": "tidy"}])
async def test_a_user_who_is_not_an_admin_is_refused(hass, hass_ws_client, hass_admin_user, command):
	assert await async_setup_component(hass, "websocket_api", {})
	llm_tools.async_register_llm_tools(hass)
	llm_tools.async_register_llm_tools(hass)  # twice is harmless
	hass_admin_user.groups = []
	client = await hass_ws_client(hass)
	await client.send_json_auto_id(command)
	assert (await client.receive_json())["error"]["code"] == "unauthorized"
