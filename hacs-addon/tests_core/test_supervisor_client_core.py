# flake8: noqa
"""The ESPHome add-on lookup against Home Assistant's real Supervisor client.

The lookup no longer calls the Supervisor itself (Core's ``SUPERVISOR_TOKEN``
over ``http://supervisor`` is deprecated in 2026.12 and gone in 2027.6): it
asks Home Assistant for its client and reads the client's objects.  The main
suite fakes that client, so nothing there notices if the real one renames a
field or changes a method.  Here the real ``aiohasupervisor`` client parses
real Supervisor replies (the library's own fixtures, with the ESPHome add-on's
values) from a local server, and the lookup has to come out the same.

The fixtures are the 0.11.0 shapes.  The integration's floor is Core 2025.6,
which pins 0.3.1: ``addons.list()``, ``addons.addon_info()`` and the fields
read here (slug, name, state, network, ingress, ingress_port) are all in
0.3.1 too, checked by reading it.
"""
import json
from pathlib import Path

import pytest
from aiohasupervisor import SupervisorClient
from aiohttp import web

import custom_components.vomesync.relay_client as rc

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name):
	return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
async def supervisor(socket_enabled, aiohttp_server, aiohttp_client):
	"""A real Supervisor client talking to a stand-in Supervisor; ``.calls`` lists the paths asked for."""
	calls = []
	info = _fixture("supervisor_addon_info.json")
	listing = _fixture("supervisor_addons_list.json")

	async def _addons(request):
		calls.append(request.path)
		return web.json_response(listing)

	async def _info(request):
		calls.append(request.path)
		if request.match_info["slug"] != info["data"]["slug"]:
			return web.json_response({"result": "error", "message": "Addon is not installed"}, status=400)
		return web.json_response(info)

	app = web.Application()
	app.router.add_get("/addons", _addons)
	app.router.add_get("/addons/{slug}/info", _info)
	server = await aiohttp_server(app)
	session = (await aiohttp_client(server)).session
	client = SupervisorClient(str(server.make_url("")), "test", session=session)
	client.calls = calls
	client.listing = listing
	client.info = info
	return client


def _relay(monkeypatch, supervisor):
	monkeypatch.setattr(rc, "_supervisor_client", lambda _hass: (supervisor, None))
	return rc.RelayClient(None, server_id="rly-1", secret="sek", session=object())


def test_home_assistant_still_offers_its_supervisor_client():
	# What _supervisor_client imports. If this moves, the lookup reports
	# "Supervisor add-on lookup failed" on every HAOS home.
	from homeassistant.components.hassio import get_supervisor_client

	assert callable(get_supervisor_client)


async def test_no_supervisor_on_a_core_without_hassio(hass):
	# A real hass with hassio not loaded: Container and Core installs.
	assert "hassio" not in hass.config.components
	assert rc._supervisor_client(hass) == (None, None)
	relay = rc.RelayClient(hass, server_id="rly-1", secret="sek", session=object())
	base, problem = await relay._resolve_esphome_base()
	assert base is None and "no Supervisor on this install" in problem


async def test_lookup_finds_the_started_addon_on_its_ingress_port(monkeypatch, supervisor):
	relay = _relay(monkeypatch, supervisor)
	base, problem = await relay._resolve_esphome_base()
	assert problem is None
	assert base == "http://127.0.0.1:64279"
	assert supervisor.calls == ["/addons", "/addons/5c53de3b_esphome/info"]


async def test_lookup_prefers_a_mapped_web_port(monkeypatch, supervisor):
	supervisor.info["data"]["network"] = {"6052/tcp": 6052}
	relay = _relay(monkeypatch, supervisor)
	base, problem = await relay._resolve_esphome_base()
	assert (base, problem) == ("http://5c53de3b-esphome:6052", None)


async def test_lookup_names_an_addon_that_is_not_running(monkeypatch, supervisor):
	for addon in supervisor.listing["data"]["addons"]:
		addon["state"] = "stopped"
	relay = _relay(monkeypatch, supervisor)
	base, problem = await relay._resolve_esphome_base()
	assert base is None
	assert "installed but not running" in problem
	assert "ESPHome Device Builder" in problem
	assert supervisor.calls == ["/addons"]


async def test_lookup_says_when_there_is_no_esphome_addon(monkeypatch, supervisor):
	supervisor.listing["data"]["addons"] = supervisor.listing["data"]["addons"][:1]
	relay = _relay(monkeypatch, supervisor)
	base, problem = await relay._resolve_esphome_base()
	assert base is None and "ESPHome add-on not found" in problem


async def test_lookup_falls_back_when_the_supervisor_refuses_the_info(monkeypatch, supervisor):
	supervisor.info["data"]["slug"] = "something_else"
	relay = _relay(monkeypatch, supervisor)
	base, problem = await relay._resolve_esphome_base()
	assert (base, problem) == ("http://5c53de3b-esphome:6052", None)
