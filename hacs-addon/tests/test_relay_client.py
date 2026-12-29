# flake8: noqa
"""Tests for the Vome relay client (outbound tunnel) on the component side.

Covers the bits that make the relay safe and correct without a live WebSocket:
* execute() only runs /api paths, uses the configured/minted local token (the
  Supervisor /core/api proxy 401s core's own token, so it is never used), and
  turns local failures into status 0;
* a local access token is minted via hass.auth (find-or-create semantics);
* ha_rpc handling replies with a well-formed ha_rpc_response;
* the device-authorisation HTTP helpers post to the right endpoints.

Mirrors the AsyncMock(session) style used in test_api_client.py.
"""
import asyncio
import base64
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

import custom_components.vomesync.esphome_ws as esphome_ws
import custom_components.vomesync.relay_client as rc
from custom_components.vomesync.relay_client import (
	RELAY_TOKEN_CLIENT_NAME,
	RelayClient,
	_filter_forward_headers,
	_safe_path_portion,
	_to_ws_url,
	async_ensure_local_access_token,
	async_fetch_health_report,
	async_poll_device_token,
	async_request_device_code,
	async_start_health_check,
	resolve_local_core_url,
)
from custom_components.vomesync.const import (
	DEFAULT_LOCAL_CORE_URL,
	FILES_MAX_ENTRIES,
	FILES_MAX_MEDIA_READ_BYTES,
	RELAY_RPC_MAX_BINARY_BYTES,
)


def _mock_session_with_response(status=200, text="{}"):
	mock_response = AsyncMock()
	mock_response.status = status
	mock_response.text.return_value = text
	mock_response.raise_for_status = MagicMock()
	session = AsyncMock(spec=aiohttp.ClientSession)
	session.request.return_value.__aenter__.return_value = mock_response
	session.post.return_value.__aenter__.return_value = mock_response
	return session, mock_response


def _client(session, **kwargs):
	return RelayClient(None, server_id="rly-1", secret="sek", session=session, **kwargs)


def _fake_hass(
	*,
	port=None,
	ssl=False,
	server_host=None,
	api_port=None,
	api_ssl=False,
	internal_url=None,
):
	"""A minimal stand-in for the bits of hass the URL resolver reads."""
	return SimpleNamespace(
		http=SimpleNamespace(
			server_port=port,
			ssl_certificate="/ssl/fullchain.pem" if ssl else None,
			server_host=server_host,
		),
		config=SimpleNamespace(
			api=SimpleNamespace(port=api_port, use_ssl=api_ssl),
			internal_url=internal_url,
		),
		data={},
	)


def _client_on(hass, session, **kwargs):
	return RelayClient(hass, server_id="rly-1", secret="sek", session=session, **kwargs)


def _mock_session_for_forward(status=200, body=b"ok", headers=None):
	"""Session for the *forwarding* path, which reads bytes via resp.read().

	The shared _mock_session_with_response only fills .text, which is what
	execute() uses — forwarding needs read() to return real bytes.
	"""
	resp = AsyncMock()
	resp.status = status
	resp.read = AsyncMock(return_value=body)
	resp.headers = MagicMock()
	resp.headers.items = MagicMock(return_value=list((headers or {}).items()))
	session = AsyncMock(spec=aiohttp.ClientSession)
	session.request.return_value.__aenter__.return_value = resp
	return session, resp


class TestSafePathPortion:
	def test_returns_portion_without_query(self):
		assert _safe_path_portion("/api/states") == "/api/states"
		assert _safe_path_portion("/edit?configuration=x.yaml") == "/edit"

	def test_rejects_non_absolute_or_non_string(self):
		assert _safe_path_portion("api/states") is None
		assert _safe_path_portion(None) is None
		assert _safe_path_portion(123) is None

	def test_rejects_dot_segments_literal_and_encoded(self):
		# URL clients normalise '..' when building the URL, so these would
		# otherwise escape a startswith('/api/') allowlist.
		assert _safe_path_portion("/api/../auth/token") is None
		assert _safe_path_portion("/api/%2e%2e/auth/token") is None
		assert _safe_path_portion("/api/./states") is None
		assert _safe_path_portion("/edit/../delete?configuration=x") is None


class TestExecute:
	@pytest.mark.asyncio
	async def test_rejects_non_api_path(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		status, body, error = await client.execute("GET", "/auth/token", None)
		assert status == 0 and body is None and "non-/api" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_rejects_unsupported_method(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		status, body, error = await client.execute("PATCH", "/api/states", None)
		assert status == 0 and "PATCH" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_rejects_dot_segment_escape(self):
		session, _ = _mock_session_with_response()
		client = _client(session, local_token="llt")
		for hostile in ("/api/../auth/token", "/api/%2e%2e/auth/token"):
			status, body, error = await client.execute("GET", hostile, None)
			assert status == 0 and "non-/api" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_allows_api_path_with_query(self):
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client(session, local_token="llt")
		status, _body, error = await client.execute(
			"GET", "/api/history/period?filter_entity_id=light.k", None
		)
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:8123/api/history/period?filter_entity_id=light.k"

	@pytest.mark.asyncio
	async def test_no_token_available(self, monkeypatch):
		# Even with a Supervisor env present, no minted/manual token → no call:
		# the /core/api proxy must never be used (it 401s core's own token).
		monkeypatch.setenv("SUPERVISOR_TOKEN", "supervisor-tok")
		session, _ = _mock_session_with_response()
		client = _client(session)  # no local_token
		status, body, error = await client.execute("GET", "/api/states", None)
		assert status == 0 and "No local access token" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_local_token_used_against_local_url(self):
		session, _ = _mock_session_with_response(status=201, text="")
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, body, error = await client.execute("POST", "/api/services/light/turn_on", {"entity_id": "light.k"})
		assert status == 201 and error is None
		args, kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:8123/api/services/light/turn_on"
		assert kwargs["headers"]["Authorization"] == "Bearer llt"
		assert kwargs["json"] == {"entity_id": "light.k"}

	@pytest.mark.asyncio
	async def test_websocket_list_dashboards(self):
		fake_ws = AsyncMock()
		fake_ws.receive_json = AsyncMock(side_effect=[
			{"type": "auth_required"},
			{"type": "auth_ok"},
			{"type": "result", "id": 1, "success": True, "result": [{"url_path": "lovelace"}]},
		])
		fake_ws.send_json = AsyncMock()
		fake_cm = MagicMock()
		fake_cm.__aenter__ = AsyncMock(return_value=fake_ws)
		fake_cm.__aexit__ = AsyncMock(return_value=False)
		session = AsyncMock(spec=aiohttp.ClientSession)
		session.ws_connect = MagicMock(return_value=fake_cm)
		client = _client(session, local_token="llt")
		status, body, error = await client.execute(
			None, None, {"type": "lovelace/dashboards/list"}, target="websocket"
		)
		assert status == 200 and error is None
		assert json.loads(body) == [{"url_path": "lovelace"}]
		session.ws_connect.assert_called_once()

	@pytest.mark.asyncio
	async def test_websocket_registry_list_allowed(self):
		fake_ws = AsyncMock()
		fake_ws.receive_json = AsyncMock(side_effect=[
			{"type": "auth_required"},
			{"type": "auth_ok"},
			{"type": "result", "id": 1, "success": True, "result": [{"area_id": "kitchen"}]},
		])
		fake_ws.send_json = AsyncMock()
		fake_cm = MagicMock()
		fake_cm.__aenter__ = AsyncMock(return_value=fake_ws)
		fake_cm.__aexit__ = AsyncMock(return_value=False)
		session = AsyncMock(spec=aiohttp.ClientSession)
		session.ws_connect = MagicMock(return_value=fake_cm)
		client = _client(session, local_token="llt")
		status, body, error = await client.execute(
			None, None, {"type": "config/area_registry/list"}, target="websocket"
		)
		assert status == 200 and error is None
		assert json.loads(body) == [{"area_id": "kitchen"}]

	@staticmethod
	async def _ask_a_house_that_answers(result):
		"""One command to a real local WebSocket server giving this answer."""
		from aiohttp import web

		async def house(request):
			ws = web.WebSocketResponse()
			await ws.prepare(request)
			await ws.send_json({"type": "auth_required"})
			await ws.receive_json()
			await ws.send_json({"type": "auth_ok"})
			await ws.receive_json()
			await ws.send_json({"id": 1, "type": "result", "success": True, "result": result})
			await ws.receive()
			return ws

		app = web.Application()
		app.router.add_get("/api/websocket", house)
		runner = web.AppRunner(app)
		await runner.setup()
		site = web.TCPSite(runner, "127.0.0.1", 0)
		await site.start()
		port = site._server.sockets[0].getsockname()[1]
		try:
			async with aiohttp.ClientSession() as session:
				client = _client(session, local_token="llt", local_url=f"http://127.0.0.1:{port}")
				return await client.execute(None, None, {"type": "marketplace/list"}, target="websocket")
		finally:
			await runner.cleanup()

	@pytest.mark.asyncio
	async def test_an_answer_past_aiohttps_own_limit_comes_back(self):
		"""GamlaBio's Marketplace list is 4.86 MB; the default stops at 4 MiB."""
		status, body, error = await self._ask_a_house_that_answers("x" * 5_000_000)
		assert status == 200 and error is None
		assert len(json.loads(body)) == 5_000_000

	@pytest.mark.asyncio
	async def test_an_answer_too_large_to_relay_says_so(self):
		status, body, error = await self._ask_a_house_that_answers("x" * 9_000_000)
		assert status == 0 and body is None
		assert "too large to relay" in error

	@pytest.mark.asyncio
	async def test_an_answer_that_outgrows_the_frame_is_refused_too(self):
		"""It travels as a string inside a string, so escapes double twice; a
		frame over the limit drops the whole connection, not this one call."""
		status, body, error = await self._ask_a_house_that_answers("\\" * 4_100_000)
		assert status == 0 and "too large to relay" in error

	@pytest.mark.asyncio
	async def test_websocket_rejects_malformed_command(self):
		session, _ = _mock_session_with_response()
		client = _client(session, local_token="llt")
		status, body, error = await client.execute(
			None, None, {"type": "not valid"}, target="websocket"
		)
		assert status == 0 and "malformed" in error
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_default_local_url_when_not_configured(self):
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client(session, local_token="llt")
		status, body, error = await client.execute("GET", "/api/states", None)
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:8123/api/states"

	@pytest.mark.asyncio
	async def test_timeout_is_status_zero(self):
		session = AsyncMock(spec=aiohttp.ClientSession)
		import asyncio
		session.request.return_value.__aenter__.side_effect = asyncio.TimeoutError()
		client = _client(session, local_token="llt")
		status, body, error = await client.execute("GET", "/api/states", None)
		assert status == 0 and "timed out" in error

	@pytest.mark.asyncio
	async def test_client_error_is_status_zero(self):
		session = AsyncMock(spec=aiohttp.ClientSession)
		session.request.return_value.__aenter__.side_effect = aiohttp.ClientError("boom")
		client = _client(session, local_token="llt")
		status, body, error = await client.execute("GET", "/api/states", None)
		assert status == 0 and "error" in error.lower()


class TestEsphome:
	@pytest.mark.asyncio
	async def test_rejects_disallowed_path(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		status, body, error = await client.execute("GET", "/secrets", None, "esphome")
		assert status == 0 and "non-allowlisted" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_rejects_prefix_lookalikes_and_traversal(self):
		# startswith() would have passed all of these; exact matching must not.
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		for hostile in (
			"/devices-x",
			"/versions",
			"/editanything",
			"/edit/../delete?configuration=x.yaml",
			"/vome-remote-build-x",
		):
			status, _body, error = await client.execute("GET", hostile, None, "esphome")
			assert status == 0 and "non-allowlisted" in error, hostile
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_remote_build_pair_drives_preview_then_request(self):
		pin = "a" * 64

		def responder(command, mid, args):
			if command == "remote_build/preview_pair":
				assert args == {"hostname": "esphome-build.vome.io", "port": 16100}
				return [{
					"message_id": mid,
					"result": {"pin_sha256": pin, "requires_pairing_key": True},
				}]
			if command == "remote_build/request_pair":
				assert args["hostname"] == "esphome-build.vome.io"
				assert args["port"] == 16100
				assert args["pairing_key"] == "8MC5-KAXV-NN6N-PWAA"
				assert args["pin_sha256"] == pin
				return [{"message_id": mid, "result": {"status": "APPROVED"}}]
			return [{"message_id": mid, "error_code": "unknown", "details": command}]

		dash = _FakeWsDashboard(responder=responder)
		session = _session_for_ws(dash)
		client = _client(session, esphome_url="http://esp:6052")
		status, body, error = await client.execute(
			"POST",
			"/vome-remote-build",
			{
				"hostname": "esphome-build.vome.io",
				"port": 16100,
				"pairing_key": "8MC5-KAXV-NN6N-PWAA",
			},
			"esphome",
		)
		assert status == 200 and error is None
		assert json.loads(body)["pin_sha256"] == pin
		assert [frame["command"] for frame in dash.sent] == [
			"remote_build/preview_pair",
			"remote_build/request_pair",
		]
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_remote_build_refuses_localhost_and_rfc1918(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		payload = {"port": 16100, "pairing_key": "8MC5-KAXV-NN6N-PWAA"}
		for host in ("localhost", "box.local", "192.168.1.5", "10.0.0.2", "127.0.0.1"):
			status, _body, error = await client.execute(
				"POST",
				"/vome-remote-build",
				{**payload, "hostname": host},
				"esphome",
			)
			assert status == 0 and "public" in error, host
		session.ws_connect.assert_not_called()
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_a_private_address_pairs_only_with_the_box_s_own_fingerprint(self):
		"""GamlaBio Hosted cannot reach its own host's public address, only the
		host's address on its VM link (13 Nov 2026). With the fingerprint Vome
		saw when it started the box, whatever answers there must be that box."""
		pin = "e1 68 08 32 77 64 9f e1 07 c2 20 7d 25 cb 48 b4 cf 53 95 69 d2 99 1d 47 fb cf 69 ad 96 97 75 26"
		bare = pin.replace(" ", "")

		def responder(command, mid, args):
			if command == "remote_build/preview_pair":
				return [{"message_id": mid, "result": {"pin_sha256": bare}}]
			if command == "remote_build/request_pair":
				return [{"message_id": mid, "result": {"status": "APPROVED"}}]
			return [{"message_id": mid, "error_code": "unknown", "details": command}]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		payload = {"hostname": "10.100.29.241", "port": 16100, "pairing_key": "VZ78-BZJH-5B5B-7MCQ"}
		status, _body, error = await client.execute(
			"POST", "/vome-remote-build", {**payload, "pin_sha256": pin}, "esphome")
		assert status == 200 and error is None
		assert [frame["command"] for frame in dash.sent] == [
			"remote_build/preview_pair", "remote_build/request_pair"]

	@pytest.mark.asyncio
	async def test_another_fingerprint_is_refused_before_pairing(self):
		def responder(command, mid, args):
			if command == "remote_build/preview_pair":
				return [{"message_id": mid, "result": {"pin_sha256": "b" * 64}}]
			return [{"message_id": mid, "result": {"status": "APPROVED"}}]

		for host in ("10.100.29.241", "esphome-build.vome.io"):
			dash = _FakeWsDashboard(responder=responder)
			client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
			status, _body, error = await client.execute("POST", "/vome-remote-build", {
				"hostname": host, "port": 16100, "pairing_key": "VZ78-BZJH-5B5B-7MCQ",
				"pin_sha256": "a" * 64}, "esphome")
			assert status == 0 and "fingerprint does not match" in error, host
			assert [frame["command"] for frame in dash.sent] == ["remote_build/preview_pair"]

	@pytest.mark.asyncio
	async def test_a_fingerprint_does_not_open_loopback_names_or_a_bad_pin(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		payload = {"port": 16100, "pairing_key": "8MC5-KAXV-NN6N-PWAA", "pin_sha256": "a" * 64}
		for host in ("localhost", "box.local", "127.0.0.1", "169.254.1.1", "10.0.0.300"):
			status, _body, error = await client.execute(
				"POST", "/vome-remote-build", {**payload, "hostname": host}, "esphome")
			assert status == 0 and "public" in error, host
		status, _body, error = await client.execute("POST", "/vome-remote-build", {
			**payload, "hostname": "10.0.0.2", "pin_sha256": "abc"}, "esphome")
		assert status == 0 and "SHA-256" in error
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_remote_build_refuses_a_junk_key_and_privileged_port(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		status, _body, error = await client.execute(
			"POST",
			"/vome-remote-build",
			{"hostname": "esphome-build.vome.io", "port": 80, "pairing_key": "8MC5-KAXV-NN6N-PWAA"},
			"esphome",
		)
		assert status == 0 and "port" in error.lower()
		status, _body, error = await client.execute(
			"POST",
			"/vome-remote-build",
			{"hostname": "esphome-build.vome.io", "port": 16100, "pairing_key": "nope!!"},
			"esphome",
		)
		assert status == 0 and "key" in error.lower()
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_remote_build_get_is_refused(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		status, _body, error = await client.execute(
			"GET", "/vome-remote-build", None, "esphome"
		)
		assert status == 0 and "Unsupported ESPHome method" in error
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_rejects_unsupported_method(self):
		session, _ = _mock_session_with_response()
		client = _client(session, esphome_url="http://esp:6052")
		status, body, error = await client.execute("DELETE", "/devices", None, "esphome")
		assert status == 0 and "Unsupported ESPHome method" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_explicit_url_list_devices(self):
		session, _ = _mock_session_with_response(status=200, text='[{"name":"x"}]')
		client = _client(session, esphome_url="http://esp:6052/")
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 200 and body == '[{"name":"x"}]' and error is None
		args, kwargs = session.request.call_args
		assert args[0] == "GET"
		assert args[1] == "http://esp:6052/devices"
		assert kwargs["data"] is None

	@pytest.mark.asyncio
	async def test_save_config_writes_over_the_ws_api(self):
		# ESPHome deleted /edit when it split the dashboard out; the path now
		# serves the single-page app, so a write there went nowhere at all. The
		# relay contract above is unchanged — the translation happens here.
		dash = _FakeWsDashboard(responder=lambda c, mid, a: [{"message_id": mid, "result": None}])
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		yaml = "esphome:\n  name: x\n"

		status, body, error = await client.execute(
			"POST", "/edit?configuration=x.yaml", yaml, "esphome"
		)

		assert status == 200 and error is None
		assert dash.sent[0]["command"] == "devices/update_config"
		assert dash.sent[0]["args"] == {"configuration": "x.yaml", "content": yaml}

	@pytest.mark.asyncio
	async def test_get_config_reads_over_the_ws_api(self):
		dash = _FakeWsDashboard(
			responder=lambda c, mid, a: [{"message_id": mid, "result": "esphome:\n  name: x\n"}]
		)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")

		status, body, error = await client.execute("GET", "/edit?configuration=x.yaml", None, "esphome")

		assert status == 200 and error is None
		assert body == "esphome:\n  name: x\n"
		assert dash.sent[0]["command"] == "devices/get_config"

	@pytest.mark.asyncio
	async def test_migrate_reports_the_rules_a_config_still_needs(self):
		# ESPHome shows these as a banner in its own UI, which an agent never
		# sees — so it goes on writing deprecated spellings.
		change = {
			"kind": "action",
			"old": "homeassistant.service",
			"new": "homeassistant.action",
			"since": "2024.8",
			"required": False,
		}

		def responder(command, mid, args):
			if command == "devices/get_config":
				return [{"message_id": mid, "result": "esphome:\n  name: x\n"}]
			return [{"message_id": mid, "result": {"yaml_diff": {}, "changes": [change]}}]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")

		status, body, error = await client.execute(
			"GET", "/migrate?configuration=x.yaml", None, "esphome"
		)

		assert status == 200 and error is None
		report = json.loads(body)
		assert report["migrations_pending"] is True
		assert report["required"] is False
		assert report["changes"][0]["new"] == "homeassistant.action"
		assert [f["command"] for f in dash.sent] == ["devices/get_config", "editor/migrate_config"]

	@pytest.mark.asyncio
	async def test_migrate_reports_a_clean_config_as_nothing_to_do(self):
		def responder(command, mid, args):
			if command == "devices/get_config":
				return [{"message_id": mid, "result": "esphome:\n"}]
			return [{"message_id": mid, "result": {"yaml_diff": None, "changes": []}}]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		status, body, _err = await client.execute(
			"GET", "/migrate?configuration=x.yaml", None, "esphome"
		)
		assert status == 200
		assert json.loads(body)["migrations_pending"] is False

	@pytest.mark.asyncio
	async def test_migrate_flags_a_rename_the_installed_esphome_already_rejects(self):
		# "required" is the difference between tidy-up and "this stops compiling".
		def responder(command, mid, args):
			if command == "devices/get_config":
				return [{"message_id": mid, "result": "esphome:\n"}]
			return [{"message_id": mid, "result": {"changes": [{"old": "a", "new": "b", "required": True}]}}]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		_status, body, _err = await client.execute(
			"GET", "/migrate?configuration=x.yaml", None, "esphome"
		)
		assert json.loads(body)["required"] is True

	@pytest.mark.asyncio
	async def test_refuses_the_shared_secrets_file(self):
		# secrets.yaml holds wifi PSK, API encryption keys and OTA passwords for
		# every device. A device's YAML refers to secrets by name, so nothing
		# legitimate needs their values — and reading needs only ha:read.
		dash = _FakeWsDashboard()
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")

		for method, path, body in (
			("GET", "/edit?configuration=secrets.yaml", None),
			("POST", "/edit?configuration=secrets.yaml", "wifi_password: hunter2\n"),
			("GET", "/migrate?configuration=SECRETS.YAML", None),
		):
			status, _body, error = await client.execute(method, path, body, "esphome")
			assert status == 0, path
			assert "secrets.yaml" in error, path
		# Never opened a socket to the dashboard, let alone asked it for the file.
		assert dash.sent == []

	@pytest.mark.asyncio
	async def test_config_over_ws_rejects_a_hostile_filename(self):
		dash = _FakeWsDashboard()
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		status, _body, error = await client.execute(
			"GET", "/edit?configuration=../../secrets.yaml", None, "esphome"
		)
		assert status == 0 and "Invalid ESPHome configuration filename" in error
		assert dash.sent == []

	# The official add-on's shape: host-networked, web port disabled, dashboard
	# behind a dynamic ingress port (nginx admits only Supervisor + localhost).
	_INGRESS_INFO = {"ingress": True, "ingress_port": 64279, "network": {"6052/tcp": None}}

	@staticmethod
	def _supervisor(monkeypatch, addons, info=None, info_error=None, list_error=None):
		"""Stand in for Home Assistant's Supervisor client (aiohasupervisor).

		Discovery asks Home Assistant for its client and calls
		``addons.list()`` and ``addons.addon_info(slug)`` on it; the client
		answers with objects, and its add-on state is an enum.  Returns the
		fake, whose mocks count the calls.
		"""
		from enum import Enum

		class _State(str, Enum):
			STARTED = "started"
			STOPPED = "stopped"

		def _addon(row):
			return SimpleNamespace(
				slug=row.get("slug"), name=row.get("name"),
				state=_State(row["state"]) if row.get("state") else None,
			)

		supervisor = SimpleNamespace(addons=SimpleNamespace(
			list=AsyncMock(
				return_value=[_addon(a) for a in addons], side_effect=list_error,
			),
			addon_info=AsyncMock(
				return_value=SimpleNamespace(**{
					"ingress": False, "ingress_port": None, "network": None,
					**(info or {}),
				}),
				side_effect=info_error,
			),
		))
		monkeypatch.setattr(rc, "_supervisor_client", lambda _hass: (supervisor, None))
		return supervisor

	@staticmethod
	def _dashboard_session(status=200, text="[]"):
		"""A session for the dashboard only: the Supervisor is never reached through it."""
		session, _ = _mock_session_with_response(status=status, text=text)
		session.get = MagicMock(side_effect=AssertionError(
			"discovery must go through Home Assistant's Supervisor client"))
		return session

	@pytest.mark.asyncio
	async def test_discovery_via_supervisor_uses_ingress_port(self, monkeypatch):
		# Default add-on install: nothing listens on <hostname>:6052; the
		# dashboard is only reachable on localhost at the ingress port.
		self._supervisor(
			monkeypatch,
			[{"slug": "5c53de3b_esphome", "name": "ESPHome", "state": "started"}],
			info=self._INGRESS_INFO,
		)
		session = self._dashboard_session()
		client = _client(session)  # no explicit esphome_url
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 200 and error is None
		args, kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:64279/devices"

	@pytest.mark.asyncio
	async def test_discovery_prefers_mapped_web_port(self, monkeypatch):
		# A user-enabled web port wins over ingress (it is the documented API).
		self._supervisor(
			monkeypatch,
			[{"slug": "5c53de3b_esphome", "name": "ESPHome", "state": "started"}],
			info={"ingress": True, "ingress_port": 64279, "network": {"6052/tcp": 6052}},
		)
		session = self._dashboard_session()
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://5c53de3b-esphome:6052/devices"

	@pytest.mark.asyncio
	async def test_discovery_falls_back_when_info_unavailable(self, monkeypatch):
		# If the info call fails, fall back to the legacy <hostname>:6052 guess
		# rather than refusing outright (covers third-party dashboards).
		self._supervisor(
			monkeypatch,
			[{"slug": "a0d7b954_esphome", "name": "ESPHome", "state": "started"}],
			info_error=RuntimeError("HTTP 500"),
		)
		session = self._dashboard_session()
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://a0d7b954-esphome:6052/devices"

	@pytest.mark.asyncio
	async def test_discovery_skips_stopped_addon(self, monkeypatch):
		# A stopped add-on is unreachable: report it, don't connect.
		self._supervisor(
			monkeypatch,
			[{"slug": "5c53de3b_esphome", "name": "ESPHome Device Builder", "state": "stopped"}],
		)
		session = self._dashboard_session()
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0 and "installed but not running" in error
		assert "ESPHome Device Builder" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_discovery_prefers_started_addon(self, monkeypatch):
		self._supervisor(monkeypatch, [
			{"slug": "5c53de3b_esphome-beta", "name": "ESPHome (beta)", "state": "stopped"},
			{"slug": "5c53de3b_esphome", "name": "ESPHome", "state": "started"},
		], info=self._INGRESS_INFO)
		session = self._dashboard_session()
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:64279/devices"

	@pytest.mark.asyncio
	async def test_no_esphome_addon_installed(self, monkeypatch):
		self._supervisor(monkeypatch, [{"slug": "core_mosquitto", "state": "started"}])
		session = self._dashboard_session()
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0 and "ESPHome add-on not found" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_no_dashboard_found(self):
		# hass is None here, as on any install where hassio is not loaded.
		session = self._dashboard_session()
		client = _client(session)  # no url, no Supervisor
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0 and "ESPHome dashboard not found" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_connect_error_drops_cache_and_hints(self, monkeypatch):
		# First call discovers and caches, but the connection fails: the error
		# must hint at the add-on state and the cache must be dropped so the
		# next call re-discovers (add-on may have been restarted on a new IP).
		supervisor = self._supervisor(
			monkeypatch,
			[{"slug": "5c53de3b_esphome", "name": "ESPHome", "state": "started"}],
			info=self._INGRESS_INFO,
		)
		session = self._dashboard_session()
		session.request.return_value.__aenter__.side_effect = aiohttp.ClientError("no route")
		client = _client(session)
		status, body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0 and "Check the ESPHome add-on is running" in error
		assert client._esphome_base_cache is None
		# Second call re-runs discovery (list + info per attempt) rather than
		# reusing a stale base.
		await client.execute("GET", "/devices", None, "esphome")
		assert supervisor.addons.list.await_count == 2
		assert supervisor.addons.addon_info.await_count == 2

	@pytest.mark.asyncio
	async def test_supervisor_lookup_failure_is_reported_not_raised(self, monkeypatch):
		# The client's errors are Home Assistant's own family; whatever one
		# says, the caller gets a sentence and the relay loop keeps running.
		self._supervisor(monkeypatch, [], list_error=RuntimeError("Supervisor is restarting"))
		session = self._dashboard_session()
		client = _client(session)
		status, _body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0
		assert error == "Supervisor add-on lookup failed: Supervisor is restarting"
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_supervisor_client_problem_is_passed_on(self, monkeypatch):
		# hassio is loaded but its client cannot be had: that is not "no
		# Supervisor on this install", and must not be reported as it.
		monkeypatch.setattr(
			rc, "_supervisor_client",
			lambda _hass: (None, "Supervisor add-on lookup failed: not set up"),
		)
		client = _client(self._dashboard_session())
		status, _body, error = await client.execute("GET", "/devices", None, "esphome")
		assert status == 0 and error == "Supervisor add-on lookup failed: not set up"

	def test_no_supervisor_client_without_hassio(self, monkeypatch):
		# Container / Core installs: hassio is not loaded, and the Supervisor
		# token being in the environment changes nothing — it is never read.
		monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
		assert rc._supervisor_client(None) == (None, None)
		hass = SimpleNamespace(config=SimpleNamespace(components={"http", "esphome"}))
		assert rc._supervisor_client(hass) == (None, None)

	def test_supervisor_client_is_home_assistants_own(self, monkeypatch):
		# With hassio loaded the client comes from the hassio integration and
		# from nowhere else; if that import or call fails it is a problem to
		# report, not a missing Supervisor.
		import sys
		import types

		hass = SimpleNamespace(config=SimpleNamespace(components={"hassio"}))
		sentinel = object()
		fake = types.ModuleType("homeassistant.components.hassio")
		fake.get_supervisor_client = lambda given: sentinel if given is hass else None
		monkeypatch.setitem(sys.modules, "homeassistant.components.hassio", fake)
		assert rc._supervisor_client(hass) == (sentinel, None)

		def _boom(_hass):
			raise KeyError("hassio")

		fake.get_supervisor_client = _boom
		client, problem = rc._supervisor_client(hass)
		assert client is None and problem.startswith("Supervisor add-on lookup failed")


class TestMessageHandling:
	@pytest.mark.asyncio
	async def test_ha_rpc_sends_response(self, monkeypatch):
		session, _ = _mock_session_with_response()
		client = _client(session)
		client.execute = AsyncMock(return_value=(200, '{"ok":true}', None))
		ws = AsyncMock()
		await client._handle_rpc(ws, {"requestId": "r1", "method": "GET", "path": "/api/states", "body": None})
		ws.send_str.assert_called_once()
		sent = json.loads(ws.send_str.call_args[0][0])
		assert sent == {"type": "ha_rpc_response", "requestId": "r1", "status": 200, "body": '{"ok":true}'}

	@pytest.mark.asyncio
	async def test_ha_rpc_error_included(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		client.execute = AsyncMock(return_value=(0, None, "offline"))
		ws = AsyncMock()
		await client._handle_rpc(ws, {"requestId": "r2", "method": "GET", "path": "/api/x"})
		sent = json.loads(ws.send_str.call_args[0][0])
		assert sent["status"] == 0 and sent["error"] == "offline" and "body" not in sent

	@pytest.mark.asyncio
	async def test_handle_text_ping_pongs(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		ws = AsyncMock()
		await client._handle_text(ws, json.dumps({"type": "ping"}))
		sent = json.loads(ws.send_str.call_args[0][0])
		assert sent["type"] == "pong"

	@pytest.mark.asyncio
	async def test_handle_text_ignores_garbage(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		ws = AsyncMock()
		await client._handle_text(ws, "not json")
		ws.send_str.assert_not_called()

	@pytest.mark.asyncio
	async def test_handle_text_routes_ha_rpc(self):
		session, _ = _mock_session_with_response()
		client = _client(session)
		client._handle_rpc = AsyncMock()
		ws = AsyncMock()
		await client._handle_text(ws, json.dumps({"type": "ha_rpc", "requestId": "r"}))
		client._handle_rpc.assert_called_once()


class TestEnsureLocalAccessToken:
	"""Find-or-create semantics for the minted local access token."""

	@staticmethod
	def _fake_hass(owner, users=()):
		from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN

		hass = MagicMock()
		hass.auth.async_get_owner = AsyncMock(return_value=owner)
		hass.auth.async_get_users = AsyncMock(return_value=list(users))
		new_refresh = MagicMock()
		new_refresh.client_name = RELAY_TOKEN_CLIENT_NAME
		new_refresh.token_type = TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
		hass.auth.async_create_refresh_token = AsyncMock(return_value=new_refresh)
		hass.auth.async_create_access_token = MagicMock(return_value="jwt-token")
		return hass, new_refresh

	@staticmethod
	def _user(refresh_tokens=None, *, active=True, admin=True, system=False):
		user = MagicMock()
		user.refresh_tokens = refresh_tokens or {}
		user.is_active = active
		user.is_admin = admin
		user.system_generated = system
		user.name = "Owner"
		return user

	@pytest.mark.asyncio
	async def test_creates_token_for_owner_when_missing(self):
		owner = self._user()
		hass, new_refresh = self._fake_hass(owner)
		token = await async_ensure_local_access_token(hass)
		assert token == "jwt-token"
		_args, kwargs = hass.auth.async_create_refresh_token.call_args
		assert kwargs["client_name"] == RELAY_TOKEN_CLIENT_NAME
		hass.auth.async_create_access_token.assert_called_once_with(new_refresh)

	@pytest.mark.asyncio
	async def test_reuses_existing_relay_refresh_token(self):
		from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN

		existing = MagicMock()
		existing.client_name = RELAY_TOKEN_CLIENT_NAME
		existing.token_type = TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
		owner = self._user({"rt1": existing})
		hass, _ = self._fake_hass(owner)
		token = await async_ensure_local_access_token(hass)
		assert token == "jwt-token"
		hass.auth.async_create_refresh_token.assert_not_called()
		hass.auth.async_create_access_token.assert_called_once_with(existing)

	@pytest.mark.asyncio
	async def test_ignores_other_long_lived_tokens(self):
		from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN

		other = MagicMock()
		other.client_name = "Some other tool"
		other.token_type = TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
		owner = self._user({"rt1": other})
		hass, _ = self._fake_hass(owner)
		await async_ensure_local_access_token(hass)
		hass.auth.async_create_refresh_token.assert_called_once()

	@pytest.mark.asyncio
	async def test_falls_back_to_active_admin_without_owner(self):
		admin = self._user()
		non_admin = self._user(admin=False)
		hass, _ = self._fake_hass(None, users=[non_admin, admin])
		token = await async_ensure_local_access_token(hass)
		assert token == "jwt-token"
		args, _kwargs = hass.auth.async_create_refresh_token.call_args
		assert args[0] is admin

	@pytest.mark.asyncio
	async def test_returns_none_without_any_eligible_user(self):
		system_user = self._user(system=True)
		hass, _ = self._fake_hass(None, users=[system_user])
		assert await async_ensure_local_access_token(hass) is None
		hass.auth.async_create_refresh_token.assert_not_called()


class TestDeviceHelpers:
	@pytest.mark.asyncio
	async def test_request_device_code(self):
		session, _ = _mock_session_with_response(
			text=json.dumps({"device_code": "dc", "user_code": "AAAA-BBBB"})
		)
		# json() must return the parsed body
		session.post.return_value.__aenter__.return_value.json.return_value = {
			"device_code": "dc", "user_code": "AAAA-BBBB"
		}
		result = await async_request_device_code(
			session, "https://vome.io", name="My HA", instance_id="uuid-1",
		)
		assert result["device_code"] == "dc"
		args, kwargs = session.post.call_args
		assert args[0] == "https://vome.io/api/v1/relay/device/code"
		# The instance id rides along so Vome can tell a re-link from a
		# new house — see test_health_score.TestTheSameHouseComingBack.
		assert kwargs["json"] == {"name": "My HA", "instance_id": "uuid-1"}

	@pytest.mark.asyncio
	async def test_poll_device_token(self):
		session, _ = _mock_session_with_response()
		session.post.return_value.__aenter__.return_value.json.return_value = {"status": "pending"}
		result = await async_poll_device_token(session, "https://vome.io", "dc")
		assert result == {"status": "pending"}
		args, kwargs = session.post.call_args
		assert args[0] == "https://vome.io/api/v1/relay/device/token"
		assert kwargs["json"] == {"device_code": "dc"}


class TestAgentRequest:
	"""``_agent_request`` backs the health-check start/fetch endpoints.

	A relay secret issued by one Vome (e.g. staging) presented to a
	*different* one (e.g. production, if an entry's stored ``portal_url``
	ever drifts from where its credentials actually came from) gets a 404
	"Unknown server" body from health-check's POST — a real failure, not
	the harmless "no report yet" 404 the GET endpoint also sends. Both used
	to be treated alike (only 401/403/5xx raised), so the health-check POST
	quietly no-op'd, ``async_run_check`` read no ``status`` off the error
	body and defaulted to "queued", and the button reported success while
	nothing happened server-side.
	"""

	@pytest.mark.asyncio
	async def test_an_error_body_raises_even_on_404(self):
		session, resp = _mock_session_with_response(status=404, text='{"error": "Unknown server."}')
		resp.json.return_value = {"error": "Unknown server."}
		with pytest.raises(RuntimeError, match="Unknown server"):
			await async_start_health_check(session, "https://vome.io", "sek")

	@pytest.mark.asyncio
	async def test_a_bodyless_404_is_the_legitimate_not_yet_case(self):
		session, resp = _mock_session_with_response(status=404, text='{"status": "none", "report": null}')
		resp.json.return_value = {"status": "none", "report": None}
		result = await async_fetch_health_report(session, "https://vome.io", "sek")
		assert result["_status"] == 404
		assert result["status"] == "none"

	@pytest.mark.asyncio
	async def test_a_normal_success_passes_through(self):
		session, resp = _mock_session_with_response(status=202, text='{"status": "queued"}')
		resp.json.return_value = {"status": "queued"}
		result = await async_start_health_check(session, "https://vome.io", "sek")
		assert result == {"status": "queued", "_status": 202}


# ── Full-UI forwarding (the paid friendly-domain remote access) ──────────────

def _mock_session_for_http(status=200, headers=None, body=b""):
	"""Session whose request() yields a response with read()/status/headers.

	Uses a real CIMultiDict so duplicate headers (several Set-Cookie) survive,
	exactly as aiohttp would surface them from the local Home Assistant.
	"""
	from multidict import CIMultiDict

	resp = AsyncMock()
	resp.status = status
	resp.read.return_value = body
	resp.headers = CIMultiDict(headers or [])
	session = AsyncMock(spec=aiohttp.ClientSession)
	session.request.return_value.__aenter__.return_value = resp
	return session, resp


class _FakeMsg:
	def __init__(self, type_, data):
		self.type = type_
		self.data = data


class _FakeLocalWS:
	"""A minimal stand-in for the local HA frontend WebSocket."""

	def __init__(self, incoming=None):
		self._incoming = list(incoming or [])
		self.sent_str: list[str] = []
		self.sent_bytes: list[bytes] = []
		self.sent_json: list[dict] = []
		self.closed = False

	def __aiter__(self):
		self._it = iter(self._incoming)
		return self

	async def __anext__(self):
		try:
			return next(self._it)
		except StopIteration:
			raise StopAsyncIteration

	async def send_str(self, s):
		self.sent_str.append(s)

	async def send_json(self, obj):
		self.sent_json.append(obj)

	async def send_bytes(self, b):
		self.sent_bytes.append(b)

	async def close(self):
		self.closed = True


class _FakeWsDashboard:
	"""Stand-in for esphome-device-builder's multiplexed ``/ws`` endpoint.

	Opens with a server-info frame like the real one, then answers each command
	through ``responder`` so a test can script the exact frame sequence it wants
	to see translated.
	"""

	def __init__(self, *, requires_auth=False, responder=None, hang_when_empty=False):
		self.sent: list[dict] = []
		self.closed = False
		# The real socket waits for the next frame; the default here reports a
		# close instead, which is quicker for tests that never expect a wait.
		self._hang = hang_when_empty
		self._more = asyncio.Event()
		self._queue: list[dict] = [{
			"server_version": "1.13.1",
			"esphome_version": "2026.8.2",
			"port": 6052,
			"ha_addon": True,
			"requires_auth": requires_auth,
		}]
		self._responder = responder or (lambda command, message_id, args: [])

	async def send_json(self, obj):
		self.sent.append(obj)
		self._queue.extend(
			self._responder(obj.get("command"), obj.get("message_id"), obj.get("args") or {})
		)
		self._more.set()

	async def receive(self):
		while not self._queue and self._hang:
			self._more.clear()
			await self._more.wait()
		if not self._queue:
			return _FakeMsg(aiohttp.WSMsgType.CLOSED, None)
		return _FakeMsg(aiohttp.WSMsgType.TEXT, json.dumps(self._queue.pop(0)))

	async def close(self):
		self.closed = True


def _ws_frames(ws):
	"""The line/exit frames the relay forwarded upward, decoded."""
	return [
		json.loads(p["text"])
		for p in _sent_payloads(ws)
		if p.get("type") == "ws_data" and "text" in p
	]


def _session_for_ws(fake_local):
	# aiohttp's ws_connect returns a context manager that is *also* awaitable;
	# under spec= it mocks as sync, so wire it as an AsyncMock explicitly.
	session = AsyncMock(spec=aiohttp.ClientSession)
	session.ws_connect = AsyncMock(return_value=fake_local)
	return session


def _sent_payloads(ws):
	"""Decode every JSON frame written to a mocked relay socket."""
	return [json.loads(c[0][0]) for c in ws.send_str.call_args_list]


class TestForwardHelpers:
	def test_filter_strips_hop_by_hop_and_keeps_duplicates(self):
		pairs = [
			("Content-Type", "text/html"),
			("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"),
			("Transfer-Encoding", "chunked"), ("Content-Length", "5"),
			("Connection", "keep-alive"), ("Host", "x"),
		]
		out = _filter_forward_headers(pairs)
		flat = [f"{k}: {v}" for k, v in out]
		assert "Content-Type: text/html" in flat
		assert flat.count("Set-Cookie: a=1") == 1 and "Set-Cookie: b=2" in flat
		lowered = {k.lower() for k, _ in out}
		assert not (lowered & {"transfer-encoding", "content-length", "connection", "host"})

	def test_filter_strips_content_encoding(self):
		# aiohttp's resp.read() transparently gunzips the body but leaves the
		# original Content-Encoding header on resp.headers; forwarding it
		# verbatim makes the browser try to gunzip already-plain bytes
		# (net::ERR_CONTENT_DECODING_FAILED).
		pairs = [("Content-Type", "text/html"), ("Content-Encoding", "gzip")]
		out = _filter_forward_headers(pairs)
		lowered = {k.lower() for k, _ in out}
		assert "content-encoding" not in lowered
		assert "Content-Type: text/html" in [f"{k}: {v}" for k, v in out]

	def test_filter_strips_relay_side_proxy_hops(self):
		# The relay's nginx adds these so it can rate limit per visitor. We
		# reach core over loopback, so it is not behind those proxies — and a
		# stock install without http.use_x_forwarded_for answers 400 to every
		# request carrying X-Forwarded-For, taking the whole domain down.
		pairs = [
			("Content-Type", "text/html"),
			("X-Forwarded-For", "203.0.113.9, 10.0.0.1"),
			("X-Real-IP", "203.0.113.9"),
			("X-Forwarded-Proto", "https"),
			("X-Forwarded-Host", "gamlabio.home.vome.io"),
			("X-Forwarded-Port", "443"),
			("Forwarded", "for=203.0.113.9;proto=https"),
		]
		out = _filter_forward_headers(pairs)
		assert out == [["Content-Type", "text/html"]]

	def test_notes_the_friendly_host_it_was_served_on(self):
		# Core is reached over loopback and so cannot learn its own public
		# name; watching the forwarded traffic is the only source for it.
		from custom_components.vomesync.const import DOMAIN, FORWARD_HOST_KEY
		client = _client_on(_fake_hass(), None)
		client._note_forward_host([["X-HA-Original-Host", "myhome.home.vome.io"]])
		assert client._hass.data[DOMAIN][FORWARD_HOST_KEY] == "myhome.home.vome.io"

	@pytest.mark.parametrize("bad", [
		"evil.com/../path", "evil.com host", "https://evil.com",
		"user:pw@evil.com", "", "a" * 300,
	])
	def test_refuses_a_host_it_could_not_safely_offer_as_a_url(self, bad):
		# This value is handed to the user as the address to publish, so it
		# must not be able to carry a path, credentials or a second host.
		from custom_components.vomesync.const import DOMAIN, FORWARD_HOST_KEY
		client = _client_on(_fake_hass(), None)
		client._note_forward_host([["X-HA-Original-Host", bad]])
		assert not (client._hass.data.get(DOMAIN) or {}).get(FORWARD_HOST_KEY)

	def test_a_missing_header_is_not_an_error(self):
		client = _client_on(_fake_hass(), None)
		client._note_forward_host([["Accept", "text/html"]])
		client._note_forward_host(None)

	def test_filter_accepts_dict_input(self):
		out = _filter_forward_headers({"X-Test": "1", "Connection": "close"})
		assert out == [["X-Test", "1"]]

	def test_to_ws_url_maps_scheme(self):
		assert _to_ws_url("http://127.0.0.1:8123", "/api/websocket") == "ws://127.0.0.1:8123/api/websocket"
		assert _to_ws_url("https://ha.local", "/api/websocket") == "wss://ha.local/api/websocket"
		assert _to_ws_url(None, "/api/websocket") == "ws://127.0.0.1:8123/api/websocket"


class TestForwardHttp:
	@pytest.mark.asyncio
	async def test_disabled_by_default(self):
		session, _ = _mock_session_for_http()
		client = _client(session)  # forward_ui defaults to False
		status, headers, body_b64, error = await client._execute_http_proxy(
			{"method": "GET", "path": "/lovelace"}
		)
		assert status == 0 and headers is None and "disabled" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_rejects_non_absolute_path(self):
		session, _ = _mock_session_for_http()
		client = _client(session, forward_ui=True)
		status, _h, _b, error = await client._execute_http_proxy({"path": "lovelace"})
		assert status == 0 and "non-absolute" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_forwards_request_and_mirrors_response(self):
		body = b"<html>hi</html>"
		session, _ = _mock_session_for_http(
			status=200,
			headers=[
				("Content-Type", "text/html"),
				("Set-Cookie", "s=1"), ("Set-Cookie", "t=2"),
				("Transfer-Encoding", "chunked"),
			],
			body=body,
		)
		client = _client(session, forward_ui=True, local_url="http://127.0.0.1:8123")
		status, headers, body_b64, error = await client._execute_http_proxy({
			"method": "POST", "path": "/api/foo?x=1",
			"headers": [["Cookie", "z=9"], ["Host", "drop.me"], ["Connection", "keep-alive"]],
			"bodyB64": base64.b64encode(b"payload").decode(),
		})
		assert status == 200 and error is None
		assert base64.b64decode(body_b64) == body
		# Response headers: hop-by-hop dropped, duplicate Set-Cookie preserved.
		flat = [f"{k}: {v}" for k, v in headers]
		assert "Content-Type: text/html" in flat
		assert "Set-Cookie: s=1" in flat and "Set-Cookie: t=2" in flat
		assert all(not k.lower() == "transfer-encoding" for k, _ in headers)
		# Outgoing request: redirects not followed, body decoded, host stripped.
		args, kwargs = session.request.call_args
		assert args == ("POST", "http://127.0.0.1:8123/api/foo?x=1")
		assert kwargs["allow_redirects"] is False
		assert kwargs["data"] == b"payload"
		assert "Cookie" in kwargs["headers"]
		assert "Host" not in kwargs["headers"] and "Connection" not in kwargs["headers"]

	@pytest.mark.asyncio
	async def test_redirect_passed_through(self):
		session, _ = _mock_session_for_http(status=302, headers=[("Location", "/auth")], body=b"")
		client = _client(session, forward_ui=True)
		status, headers, _b, error = await client._execute_http_proxy({"path": "/"})
		assert status == 302 and error is None
		assert ["Location", "/auth"] in headers

	@pytest.mark.asyncio
	async def test_request_body_too_large(self, monkeypatch):
		monkeypatch.setattr(rc, "RELAY_FORWARD_MAX_BODY", 4)
		session, _ = _mock_session_for_http()
		client = _client(session, forward_ui=True)
		status, _h, _b, error = await client._execute_http_proxy({
			"path": "/api/x", "bodyB64": base64.b64encode(b"toolong").decode(),
		})
		assert status == 0 and "too large" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_response_body_too_large(self, monkeypatch):
		monkeypatch.setattr(rc, "RELAY_FORWARD_MAX_BODY", 4)
		session, _ = _mock_session_for_http(body=b"abcdefgh")
		client = _client(session, forward_ui=True)
		status, _h, _b, error = await client._execute_http_proxy({"path": "/"})
		assert status == 0 and "too large" in error

	@pytest.mark.asyncio
	async def test_timeout_is_status_zero(self):
		session = AsyncMock(spec=aiohttp.ClientSession)
		import asyncio
		session.request.return_value.__aenter__.side_effect = asyncio.TimeoutError()
		client = _client(session, forward_ui=True)
		status, _h, _b, error = await client._execute_http_proxy({"path": "/"})
		assert status == 0 and "timed out" in error

	@pytest.mark.asyncio
	async def test_handle_http_proxy_sends_response(self):
		session, _ = _mock_session_for_http(status=200, headers=[("Content-Type", "text/plain")], body=b"ok")
		client = _client(session, forward_ui=True)
		ws = AsyncMock()
		await client._handle_http_proxy(ws, {"requestId": "h1", "method": "GET", "path": "/manifest.json"})
		sent = _sent_payloads(ws)[0]
		assert sent["type"] == "http_proxy_response" and sent["requestId"] == "h1"
		assert sent["status"] == 200 and base64.b64decode(sent["bodyB64"]) == b"ok"


class TestForwardWebSocket:
	@pytest.mark.asyncio
	async def test_ws_open_refused_when_disabled(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session)  # forwarding off
		ws = AsyncMock()
		await client._handle_ws_open(ws, {"socketId": "s1", "path": "/api/websocket"})
		session.ws_connect.assert_not_called()
		closed = _sent_payloads(ws)[0]
		assert closed["type"] == "ws_close" and closed["code"] == 1008

	@pytest.mark.asyncio
	async def test_ws_open_rejects_foreign_path(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, forward_ui=True)
		ws = AsyncMock()
		await client._handle_ws_open(ws, {"socketId": "s1", "path": "/evil"})
		session.ws_connect.assert_not_called()
		assert _sent_payloads(ws)[0]["type"] == "ws_close"

	@pytest.mark.asyncio
	async def test_ws_open_rejects_lookalike_and_traversal_paths(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, forward_ui=True)
		for hostile in ("/api/websocketX", "/api/websocket/../evil"):
			ws = AsyncMock()
			await client._handle_ws_open(ws, {"socketId": "s1", "path": hostile})
			assert _sent_payloads(ws)[0]["type"] == "ws_close", hostile
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_ws_open_permits_hassio_ingress_path(self):
		local = _FakeLocalWS()
		session = _session_for_ws(local)
		client = _client(session, forward_ui=True, local_url="http://127.0.0.1:8123")
		ws = AsyncMock()
		path = "/api/hassio_ingress/GSGu9YdR_f9Nnr1Fl5VUjae319uBrmWy9Oq9qsLahlU/ws"
		await client._handle_ws_open(ws, {"socketId": "s1", "path": path})
		assert session.ws_connect.call_args[0][0] == f"ws://127.0.0.1:8123{path}"

	@pytest.mark.asyncio
	async def test_ws_open_rejects_hostile_ingress_lookalikes(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, forward_ui=True)
		hostile = (
			"/api/hassio_ingress/",  # no token
			"/api/hassio_ingressX/tok/ws",  # not the ingress prefix
			"/api/hassio_ingress/tok/../../auth",  # traversal out of the namespace
		)
		for path in hostile:
			ws = AsyncMock()
			await client._handle_ws_open(ws, {"socketId": "s1", "path": path})
			assert _sent_payloads(ws)[0]["type"] == "ws_close", path
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_ws_open_acks_then_pumps_frames(self):
		local = _FakeLocalWS([
			_FakeMsg(aiohttp.WSMsgType.TEXT, '{"type":"auth_required"}'),
			_FakeMsg(aiohttp.WSMsgType.BINARY, b"\x00\x01"),
		])
		session = _session_for_ws(local)
		client = _client(session, forward_ui=True, local_url="http://127.0.0.1:8123")
		ws = AsyncMock()
		await client._handle_ws_open(ws, {"socketId": "s1", "path": "/api/websocket"})
		# The local socket was opened with the ws:// scheme + same path.
		assert session.ws_connect.call_args[0][0] == "ws://127.0.0.1:8123/api/websocket"
		pump = client._ws_pumps["s1"]
		await pump  # drain the (finite) fake frame source
		payloads = _sent_payloads(ws)
		assert payloads[0] == {"type": "ws_open_ack", "socketId": "s1"}
		text_frame = next(p for p in payloads if p.get("type") == "ws_data" and "text" in p)
		assert text_frame["text"] == '{"type":"auth_required"}'
		bin_frame = next(p for p in payloads if p.get("type") == "ws_data" and "dataB64" in p)
		assert base64.b64decode(bin_frame["dataB64"]) == b"\x00\x01"
		assert payloads[-1]["type"] == "ws_close"
		# Pump cleaned itself out of the live-bridge maps.
		assert "s1" not in client._ws_local and "s1" not in client._ws_pumps

	@pytest.mark.asyncio
	async def test_ws_data_forwarded_to_local(self):
		local = _FakeLocalWS()
		client = _client(_session_for_ws(local), forward_ui=True)
		client._ws_local["s1"] = local
		await client._handle_ws_data({"socketId": "s1", "text": "ping"})
		await client._handle_ws_data({"socketId": "s1", "dataB64": base64.b64encode(b"\x09").decode()})
		assert local.sent_str == ["ping"] and local.sent_bytes == [b"\x09"]

	@pytest.mark.asyncio
	async def test_ws_data_unknown_socket_is_noop(self):
		local = _FakeLocalWS()
		client = _client(_session_for_ws(local), forward_ui=True)
		await client._handle_ws_data({"socketId": "ghost", "text": "x"})
		assert local.sent_str == []

	@pytest.mark.asyncio
	async def test_ws_close_tears_down_bridge(self):
		import asyncio
		local = _FakeLocalWS()
		client = _client(_session_for_ws(local), forward_ui=True)
		client._ws_local["s1"] = local
		client._ws_pumps["s1"] = asyncio.ensure_future(asyncio.sleep(60))
		await client._handle_ws_close({"socketId": "s1"})
		assert local.closed is True
		assert "s1" not in client._ws_local and "s1" not in client._ws_pumps

	@pytest.mark.asyncio
	async def test_handle_text_routes_forwarding_messages(self):
		client = _client(AsyncMock(spec=aiohttp.ClientSession), forward_ui=True)
		client._handle_http_proxy = AsyncMock()
		client._handle_ws_open = AsyncMock()
		client._handle_ws_data = AsyncMock()
		client._handle_ws_close = AsyncMock()
		ws = AsyncMock()
		await client._handle_text(ws, json.dumps({"type": "http_proxy", "requestId": "h"}))
		await client._handle_text(ws, json.dumps({"type": "ws_open", "socketId": "s"}))
		await client._handle_text(ws, json.dumps({"type": "ws_data", "socketId": "s"}))
		await client._handle_text(ws, json.dumps({"type": "ws_close", "socketId": "s"}))
		client._handle_http_proxy.assert_called_once()
		client._handle_ws_open.assert_called_once()
		client._handle_ws_data.assert_called_once()
		client._handle_ws_close.assert_called_once()


# ── LAN TCP tunnels (raw TCP to a LAN device, e.g. RDP) ──────────────────────

class _FakeStreamReader:
	"""Yields each chunk in ``chunks`` from read(), then b"" (EOF)."""

	def __init__(self, chunks=None):
		self._chunks = list(chunks or [])

	async def read(self, _n):
		if self._chunks:
			return self._chunks.pop(0)
		return b""


class _FakeStreamWriter:
	def __init__(self):
		self.written: list[bytes] = []
		self.closed = False

	def write(self, data):
		self.written.append(data)

	async def drain(self):
		pass

	def close(self):
		self.closed = True


def _tcp_route(scheme="tcp", host="192.168.1.50", port=3389, enabled=True):
	return {
		"slug": "rdp", "name": "RDP", "host": host, "port": port,
		"scheme": scheme, "enabled": enabled, "websocket": True,
	}


class TestLanTcpOpen:
	@pytest.mark.asyncio
	async def test_tcp_scheme_opens_raw_connection_not_websocket(self, monkeypatch):
		reader, writer = _FakeStreamReader(), _FakeStreamWriter()
		open_conn = AsyncMock(return_value=(reader, writer))
		monkeypatch.setattr(rc.asyncio, "open_connection", open_conn)
		session = _session_for_ws(_FakeLocalWS())  # ws_connect must not be used
		client = _client(session, lan_routes=[_tcp_route()])
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "rdp", "/")
		open_conn.assert_called_once_with("192.168.1.50", 3389)
		session.ws_connect.assert_not_called()
		assert "s1" in client._tcp_local
		payloads = _sent_payloads(ws)
		assert payloads[0] == {"type": "ws_open_ack", "socketId": "s1"}

	@pytest.mark.asyncio
	async def test_missing_route_closes(self):
		client = _client(AsyncMock(spec=aiohttp.ClientSession), lan_routes=[])
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "rdp", "/")
		closed = _sent_payloads(ws)[0]
		assert closed["type"] == "ws_close" and closed["code"] == 1008
		assert "No LAN route configured" in closed["reason"]

	@pytest.mark.asyncio
	async def test_connect_failure_closes_with_reason(self, monkeypatch):
		monkeypatch.setattr(
			rc.asyncio, "open_connection", AsyncMock(side_effect=OSError("refused"))
		)
		client = _client(AsyncMock(spec=aiohttp.ClientSession), lan_routes=[_tcp_route()])
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "rdp", "/")
		closed = _sent_payloads(ws)[0]
		assert closed["type"] == "ws_close" and closed["code"] == 1011
		assert "connect failed" in closed["reason"]
		assert "s1" not in client._tcp_local

	@pytest.mark.asyncio
	async def test_invalid_port_closes_without_connecting(self, monkeypatch):
		open_conn = AsyncMock()
		monkeypatch.setattr(rc.asyncio, "open_connection", open_conn)
		client = _client(
			AsyncMock(spec=aiohttp.ClientSession),
			lan_routes=[_tcp_route(port=0)],
		)
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "rdp", "/")
		open_conn.assert_not_called()
		assert _sent_payloads(ws)[0]["type"] == "ws_close"

	@pytest.mark.asyncio
	async def test_http_scheme_still_uses_websocket(self):
		# Unaffected sibling behaviour: an http-scheme route still bridges via
		# ws_connect, not raw TCP — the branch in _handle_lan_ws_open must not
		# swallow the existing path.
		local = _FakeLocalWS()
		session = _session_for_ws(local)
		client = _client(session, lan_routes=[{
			"slug": "nas", "host": "192.168.1.5", "port": 80,
			"scheme": "http", "enabled": True, "websocket": True,
		}])
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "nas", "/")
		session.ws_connect.assert_called_once()
		assert "s1" not in client._tcp_local


class TestLanTcpPumpAndData:
	@pytest.mark.asyncio
	async def test_pump_forwards_bytes_then_closes(self, monkeypatch):
		reader = _FakeStreamReader([b"\x01\x02", b"\x03"])
		writer = _FakeStreamWriter()
		monkeypatch.setattr(
			rc.asyncio, "open_connection", AsyncMock(return_value=(reader, writer))
		)
		client = _client(AsyncMock(spec=aiohttp.ClientSession), lan_routes=[_tcp_route()])
		ws = AsyncMock()
		await client._handle_lan_ws_open(ws, "s1", "rdp", "/")
		await client._tcp_pumps["s1"]  # drain the finite fake stream
		payloads = _sent_payloads(ws)
		data_frames = [p for p in payloads if p.get("type") == "ws_data"]
		assert base64.b64decode(data_frames[0]["dataB64"]) == b"\x01\x02"
		assert base64.b64decode(data_frames[1]["dataB64"]) == b"\x03"
		assert payloads[-1]["type"] == "ws_close"
		assert "s1" not in client._tcp_local and "s1" not in client._tcp_pumps
		assert writer.closed is True

	@pytest.mark.asyncio
	async def test_ws_data_writes_to_tcp_socket(self):
		writer = _FakeStreamWriter()
		client = _client(AsyncMock(spec=aiohttp.ClientSession))
		client._tcp_local["s1"] = (_FakeStreamReader(), writer)
		await client._handle_ws_data({"socketId": "s1", "dataB64": base64.b64encode(b"hi").decode()})
		assert writer.written == [b"hi"]

	@pytest.mark.asyncio
	async def test_teardown_closes_tcp_writer(self):
		writer = _FakeStreamWriter()
		client = _client(AsyncMock(spec=aiohttp.ClientSession))
		client._tcp_local["s1"] = (_FakeStreamReader(), writer)
		client._tcp_pumps["s1"] = asyncio.ensure_future(asyncio.sleep(60))
		await client._teardown_tunnel("s1")
		assert writer.closed is True
		assert "s1" not in client._tcp_local and "s1" not in client._tcp_pumps


class TestLanTcpHttpProxyRefused:
	@pytest.mark.asyncio
	async def test_tcp_route_refuses_http_proxy(self):
		client = _client(
			AsyncMock(spec=aiohttp.ClientSession), forward_ui=True, lan_routes=[_tcp_route()]
		)
		status, _h, _b, error = await client._execute_http_proxy({"method": "GET", "path": "/t/rdp/"})
		assert status == 0 and "TCP-only" in error


class TestRequestLanTcpToken:
	@staticmethod
	def _hass_with_loop():
		hass = MagicMock()
		hass.loop = asyncio.get_event_loop()
		return hass

	@pytest.mark.asyncio
	async def test_returns_token_on_response(self):
		hass = self._hass_with_loop()
		client = RelayClient(hass, server_id="rly-1", secret="sek")
		fake_ws = AsyncMock()
		client._ws = fake_ws

		async def _reply_soon():
			await asyncio.sleep(0)
			sent = json.loads(fake_ws.send_str.call_args[0][0])
			await client._handle_text(fake_ws, json.dumps({
				"type": "mint_lan_tcp_token_response",
				"requestId": sent["requestId"],
				"token": "jwt-abc",
			}))

		asyncio.ensure_future(_reply_soon())
		token, error = await client.request_lan_tcp_token("rdp", 3600)
		assert error is None and token == "jwt-abc"
		sent = json.loads(fake_ws.send_str.call_args[0][0])
		assert sent["type"] == "mint_lan_tcp_token" and sent["slug"] == "rdp"

	@pytest.mark.asyncio
	async def test_not_connected_returns_error(self):
		hass = self._hass_with_loop()
		client = RelayClient(hass, server_id="rly-1", secret="sek")
		token, error = await client.request_lan_tcp_token("rdp")
		assert token is None and "not connected" in error.lower()

	@pytest.mark.asyncio
	async def test_timeout_returns_error(self, monkeypatch):
		monkeypatch.setattr(rc, "RELAY_MINT_TOKEN_TIMEOUT", 0.01)
		hass = self._hass_with_loop()
		client = RelayClient(hass, server_id="rly-1", secret="sek")
		client._ws = AsyncMock()
		token, error = await client.request_lan_tcp_token("rdp")
		assert token is None and "Timed out" in error


class TestResolveLocalCoreUrl:
	"""HA 2026.8 made the listen port a UI setting and defaulted new installs to
	port 80, so the local core URL must come from the running instance rather
	than a constant.  Getting this wrong is silent: the relay stays connected and
	reports healthy while every dispatched request fails."""

	def test_explicit_override_wins(self):
		hass = _fake_hass(port=80)
		assert resolve_local_core_url(hass, "http://10.0.0.5:8123") == "http://10.0.0.5:8123"

	def test_override_trailing_slash_stripped(self):
		assert resolve_local_core_url(None, "http://10.0.0.5:8123/") == "http://10.0.0.5:8123"

	def test_derives_port_80(self):
		assert resolve_local_core_url(_fake_hass(port=80)) == "http://127.0.0.1:80"

	def test_derives_legacy_port_8123(self):
		assert resolve_local_core_url(_fake_hass(port=8123)) == "http://127.0.0.1:8123"

	def test_local_tls_gives_https(self):
		assert resolve_local_core_url(_fake_hass(port=8123, ssl=True)) == "https://127.0.0.1:8123"

	def test_config_api_is_used_when_http_has_no_port(self):
		hass = _fake_hass(port=None, api_port=80)
		assert resolve_local_core_url(hass) == "http://127.0.0.1:80"

	def test_config_api_ssl_flag_gives_https(self):
		hass = _fake_hass(port=None, api_port=8123, api_ssl=True)
		assert resolve_local_core_url(hass) == "https://127.0.0.1:8123"

	def test_bound_to_one_interface_dials_that_interface(self):
		# Loopback is not listening in this case, so 127.0.0.1 would fail.
		hass = _fake_hass(port=80, server_host=["192.168.1.5"])
		assert resolve_local_core_url(hass) == "http://192.168.1.5:80"

	def test_bind_list_including_loopback_prefers_loopback(self):
		hass = _fake_hass(port=80, server_host=["192.168.1.5", "127.0.0.1"])
		assert resolve_local_core_url(hass) == "http://127.0.0.1:80"

	def test_bind_all_interfaces_uses_loopback(self):
		assert resolve_local_core_url(_fake_hass(port=80, server_host=["0.0.0.0"])) == "http://127.0.0.1:80"

	def test_ipv6_bind_is_bracketed(self):
		hass = _fake_hass(port=80, server_host=["fd00::1"])
		assert resolve_local_core_url(hass) == "http://[fd00::1]:80"

	def test_falls_back_to_internal_url_without_a_port(self):
		hass = _fake_hass(internal_url="https://ha.example.com/")
		assert resolve_local_core_url(hass) == "https://ha.example.com"

	def test_ignores_nonsense_internal_url(self):
		hass = _fake_hass(internal_url="not a url")
		assert resolve_local_core_url(hass) == DEFAULT_LOCAL_CORE_URL

	def test_no_hass_falls_back_to_default(self):
		assert resolve_local_core_url(None) == DEFAULT_LOCAL_CORE_URL

	def test_out_of_range_port_falls_back(self):
		assert resolve_local_core_url(_fake_hass(port=0)) == DEFAULT_LOCAL_CORE_URL
		assert resolve_local_core_url(_fake_hass(port=99999)) == DEFAULT_LOCAL_CORE_URL

	def test_unusable_hass_never_raises(self):
		# A half-built hass (http integration not started) must not break setup.
		assert resolve_local_core_url(MagicMock()) == DEFAULT_LOCAL_CORE_URL
		assert resolve_local_core_url(SimpleNamespace()) == DEFAULT_LOCAL_CORE_URL


class TestClientUsesResolvedLocalUrl:
	@pytest.mark.asyncio
	async def test_execute_dials_the_derived_port(self):
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client_on(_fake_hass(port=80), session, local_token="llt")
		status, _body, error = await client.execute("GET", "/api/states", None)
		assert status == 200 and error is None
		args, _kwargs = session.request.call_args
		assert args[1] == "http://127.0.0.1:80/api/states"

	@pytest.mark.asyncio
	async def test_port_change_is_picked_up_without_a_restart(self):
		# 2026.8 can change the port under a live relay — and roll it back five
		# minutes later — so the URL must not be captured at construction time.
		session, _ = _mock_session_with_response(status=200, text="[]")
		hass = _fake_hass(port=8123)
		client = _client_on(hass, session, local_token="llt")
		await client.execute("GET", "/api/states", None)
		assert session.request.call_args[0][1] == "http://127.0.0.1:8123/api/states"

		hass.http.server_port = 80
		await client.execute("GET", "/api/states", None)
		assert session.request.call_args[0][1] == "http://127.0.0.1:80/api/states"

	@pytest.mark.asyncio
	async def test_override_still_wins_over_derivation(self):
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client_on(
			_fake_hass(port=80), session, local_token="llt", local_url="http://10.0.0.5:8123"
		)
		await client.execute("GET", "/api/states", None)
		assert session.request.call_args[0][1] == "http://10.0.0.5:8123/api/states"

	def test_ws_bridge_target_follows_the_derived_port(self):
		client = _client_on(_fake_hass(port=80), AsyncMock(spec=aiohttp.ClientSession))
		assert _to_ws_url(client.local_url, "/api/websocket") == "ws://127.0.0.1:80/api/websocket"

	def test_ws_bridge_target_uses_wss_for_local_tls(self):
		client = _client_on(_fake_hass(port=8123, ssl=True), AsyncMock(spec=aiohttp.ClientSession))
		assert _to_ws_url(client.local_url, "/api/websocket") == "wss://127.0.0.1:8123/api/websocket"


class TestLocalTlsPrefersInternalUrl:
	"""An instance terminating its own TLS holds a cert for a hostname, so
	dialling https://127.0.0.1:port fails verification even with the right port."""

	def test_https_prefers_internal_url_over_loopback(self):
		hass = _fake_hass(port=8123, ssl=True, internal_url="https://ha.example.com:8123")
		assert resolve_local_core_url(hass) == "https://ha.example.com:8123"

	def test_https_without_internal_url_still_uses_loopback(self):
		hass = _fake_hass(port=8123, ssl=True)
		assert resolve_local_core_url(hass) == "https://127.0.0.1:8123"

	def test_plain_http_ignores_internal_url(self):
		# No cert to satisfy, so loopback is the cheaper and more reliable dial.
		hass = _fake_hass(port=80, internal_url="https://ha.example.com")
		assert resolve_local_core_url(hass) == "http://127.0.0.1:80"

	def test_override_still_beats_internal_url(self):
		hass = _fake_hass(port=8123, ssl=True, internal_url="https://ha.example.com")
		assert resolve_local_core_url(hass, "http://127.0.0.1:8123") == "http://127.0.0.1:8123"


class TestSchemeFollowsThePortSource:
	"""hass.http and hass.config.api describe the same server, so the scheme must
	come from whichever one supplied the port — OR-ing them lets a stale flag on
	the source we did not use flip us to a scheme the server is not speaking."""

	def test_http_source_ignores_a_contradictory_api_ssl_flag(self):
		hass = _fake_hass(port=80, ssl=False, api_port=8123, api_ssl=True)
		assert resolve_local_core_url(hass) == "http://127.0.0.1:80"

	def test_api_source_uses_the_api_ssl_flag(self):
		hass = _fake_hass(port=None, api_port=8123, api_ssl=True)
		# No internal_url to prefer, so it falls through to the loopback form.
		assert resolve_local_core_url(hass) == "https://127.0.0.1:8123"


class TestWebhookForwarding:
	"""Allowlisted webhooks cross the tunnel with no login and without
	full-UI forwarding — the cloudhook equivalent. Nothing else opens up."""

	@pytest.mark.asyncio
	async def test_listed_webhook_forwards_with_forward_ui_off(self):
		session, _ = _mock_session_for_forward(status=200, body=b"ok")
		client = _client_on(_fake_hass(port=8123), session,
							forward_ui=False, webhooks=["hook1"])
		status, _h, _b, error = await client._execute_http_proxy(
			{"method": "POST", "path": "/api/webhook/hook1", "headers": []})
		assert error is None and status == 200
		assert session.request.call_args[0][1] == "http://127.0.0.1:8123/api/webhook/hook1"

	@pytest.mark.asyncio
	async def test_unlisted_webhook_is_refused_with_forward_ui_off(self):
		session, _ = _mock_session_with_response(status=200, text="ok")
		client = _client_on(_fake_hass(port=8123), session,
							forward_ui=False, webhooks=["hook1"])
		status, _h, _b, error = await client._execute_http_proxy(
			{"method": "POST", "path": "/api/webhook/other", "headers": []})
		assert status == 0 and "forwarding is disabled" in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_webhooks_do_not_open_any_other_path(self):
		# The point of the feature is that it is *narrow*.
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client_on(_fake_hass(port=8123), session,
							forward_ui=False, webhooks=["hook1"])
		for path in ("/api/states", "/api/config", "/lovelace", "/auth/token"):
			status, _h, _b, error = await client._execute_http_proxy(
				{"method": "GET", "path": path, "headers": []})
			assert status == 0 and error, f"{path} was forwarded"
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_traversal_via_a_listed_id_is_refused(self):
		session, _ = _mock_session_with_response(status=200, text="ok")
		client = _client_on(_fake_hass(port=8123), session,
							forward_ui=False, webhooks=["hook1"])
		status, _h, _b, error = await client._execute_http_proxy(
			{"method": "POST", "path": "/api/webhook/hook1/../../states", "headers": []})
		assert status == 0 and error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_no_webhooks_configured_changes_nothing(self):
		session, _ = _mock_session_with_response(status=200, text="ok")
		client = _client_on(_fake_hass(port=8123), session, forward_ui=False)
		status, _h, _b, error = await client._execute_http_proxy(
			{"method": "POST", "path": "/api/webhook/hook1", "headers": []})
		assert status == 0 and "forwarding is disabled" in error

	@pytest.mark.asyncio
	async def test_forward_ui_still_carries_everything_as_before(self):
		# Adding webhooks must not narrow the existing full-UI behaviour.
		session, _ = _mock_session_for_forward(status=200, body=b"ok")
		client = _client_on(_fake_hass(port=8123), session, forward_ui=True)
		status, _h, _b, error = await client._execute_http_proxy(
			{"method": "GET", "path": "/lovelace", "headers": []})
		assert error is None and status == 200


class TestEsphomeStream:
	"""The brokered path for validate/compile/upload/logs/clean.

	These are the commands that let a remote agent flash a device and read its
	logs through the relay, with no inbound exposure and without the agent ever
	touching the dashboard directly.
	"""

	@pytest.mark.asyncio
	async def test_rejects_an_unknown_command(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, esphome_url="http://esp:6052")
		ws = AsyncMock()
		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "rm -rf", "configuration": "lr.yaml"}
		)
		session.ws_connect.assert_not_called()
		closed = _sent_payloads(ws)[0]
		assert closed["type"] == "ws_close" and closed["code"] == 1008

	@pytest.mark.asyncio
	async def test_rejects_a_hostile_configuration_name(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, esphome_url="http://esp:6052")
		for hostile in ("../../secrets.yaml", "a b.yaml", "", "x" * 200):
			ws = AsyncMock()
			await client._handle_esphome_ws_open(
				ws, "s1", {"command": "compile", "configuration": hostile}
			)
			assert _sent_payloads(ws)[0]["type"] == "ws_close", hostile
		session.ws_connect.assert_not_called()

	@pytest.mark.asyncio
	async def test_reports_why_the_dashboard_is_unavailable(self):
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session)  # no configured URL, no Supervisor in tests
		ws = AsyncMock()
		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "logs", "configuration": "lr.yaml"}
		)
		session.ws_connect.assert_not_called()
		closed = _sent_payloads(ws)[0]
		assert closed["type"] == "ws_close" and closed["code"] == 1011
		# The reason is the resolver's own explanation, not a generic failure.
		assert "ESPHome" in closed["reason"]

	@pytest.mark.asyncio
	async def test_streams_a_validate_and_translates_frames(self):
		# The dashboard speaks output/result on one multiplexed socket; the relay
		# above still sees the line/exit stream it always did.
		dash = _FakeWsDashboard(responder=lambda c, mid, a: [
			{"message_id": mid, "event": "output", "data": "INFO Reading configuration"},
			{"message_id": mid, "event": "output", "data": "INFO Configuration is valid!"},
			{"message_id": mid, "event": "result", "data": {"status": "completed", "exit_code": 0}},
		])
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		assert dash.sent[0]["command"] == "devices/validate"
		assert dash.sent[0]["args"] == {"configuration": "lr.yaml"}
		assert _ws_frames(ws) == [
			{"event": "line", "data": "INFO Reading configuration\n"},
			{"event": "line", "data": "INFO Configuration is valid!\n"},
			{"event": "exit", "code": 0},
		]
		payloads = _sent_payloads(ws)
		assert payloads[0] == {"type": "ws_open_ack", "socketId": "s1"}
		assert payloads[-1]["type"] == "ws_close"
		assert "s1" not in client._ws_local and "s1" not in client._ws_pumps

	@pytest.mark.asyncio
	async def test_compile_queues_a_job_then_follows_it(self):
		# Builds are jobs now. Going through the queue (rather than the
		# deprecated per-command socket) is also what makes an agent-triggered
		# build appear in the dashboard's own Firmware tasks panel.
		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "job-7", "status": "queued"}}]
			return [
				{"message_id": mid, "event": "output", "data": "Compiling app..."},
				{"message_id": mid, "event": "result", "data": {"status": "completed", "exit_code": 0}},
			]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "compile", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		assert [f["command"] for f in dash.sent] == ["firmware/compile", "firmware/follow_job"]
		assert dash.sent[1]["args"] == {"job_id": "job-7"}
		assert _ws_frames(ws)[-1] == {"event": "exit", "code": 0}

	@pytest.mark.asyncio
	async def test_upload_sends_the_port_and_defaults_to_ota(self):
		def responder(command, mid, args):
			if command == "firmware/upload":
				return [{"message_id": mid, "result": {"job_id": "job-8"}}]
			return [{"message_id": mid, "event": "result", "data": {"exit_code": 0}}]

		for given, expected in ((None, "OTA"), ("192.168.1.34", "192.168.1.34")):
			dash = _FakeWsDashboard(responder=responder)
			client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
			data = {"command": "upload", "configuration": "lr.yaml"}
			if given is not None:
				data["port"] = given
			await client._handle_esphome_ws_open(AsyncMock(), "s1", data)
			await client._ws_pumps["s1"]
			assert dash.sent[0]["args"] == {"configuration": "lr.yaml", "port": expected}

	@pytest.mark.asyncio
	async def test_a_non_string_port_is_never_forwarded(self):
		def responder(command, mid, args):
			if command == "firmware/upload":
				return [{"message_id": mid, "result": {"job_id": "job-9"}}]
			return [{"message_id": mid, "event": "result", "data": {"exit_code": 0}}]

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		await client._handle_esphome_ws_open(
			AsyncMock(),
			"s1",
			{"command": "upload", "configuration": "lr.yaml", "port": {"$ne": None}},
		)
		await client._ws_pumps["s1"]
		assert dash.sent[0]["args"]["port"] == "OTA"

	@pytest.mark.asyncio
	async def test_collapses_progress_bar_redraws(self):
		# One framework download redraws its bar hundreds of times. Forwarding
		# every redraw spends the whole line budget downstream on a bar and
		# crowds out the build output someone actually needs to read.
		def responder(command, mid, args):
			frames = [{"message_id": mid, "event": "output", "data": "INFO Downloading ESP-IDF"}]
			frames += [
				{"message_id": mid, "event": "output", "data": f"Downloading: [==  ] {pct}%"}
				for pct in range(0, 100)
			]
			frames.append({"message_id": mid, "event": "output", "data": "Downloading: [====] 100% Done..."})
			frames.append({"message_id": mid, "event": "output", "data": "INFO Compiling app..."})
			frames.append({"message_id": mid, "event": "result", "data": {"code": 0}})
			return frames

		dash = _FakeWsDashboard(responder=responder)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		lines = [f["data"] for f in _ws_frames(ws) if f["event"] == "line"]
		# 101 redraws become one — the last, which carries "Done".
		assert lines == [
			"INFO Downloading ESP-IDF\n",
			"Downloading: [====] 100% Done...\n",
			"INFO Compiling app...\n",
		]

	@pytest.mark.asyncio
	async def test_keeps_adjacent_bars_that_are_different_measurements(self):
		# A build's summary ends with two lines that look exactly like progress
		# bars but are the result, not a redraw. Collapsing on "looks like a bar"
		# would report Flash and silently drop RAM.
		dash = _FakeWsDashboard(responder=lambda c, mid, a: [
			{"message_id": mid, "event": "output",
			 "data": "RAM:   [======    ]  63.7% (used 79324 bytes from 124580 bytes)"},
			{"message_id": mid, "event": "output",
			 "data": "Flash: [=======   ]  71.2% (used 1307351 bytes from 1835008 bytes)"},
			{"message_id": mid, "event": "result", "data": {"code": 0}},
		])
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		lines = [f["data"] for f in _ws_frames(ws) if f["event"] == "line"]
		assert len(lines) == 2
		assert lines[0].startswith("RAM:") and lines[1].startswith("Flash:")

	@pytest.mark.asyncio
	async def test_a_trailing_progress_bar_is_not_swallowed(self):
		# The hold-and-flush must not lose a bar that is the final output.
		dash = _FakeWsDashboard(responder=lambda c, mid, a: [
			{"message_id": mid, "event": "output", "data": "Writing: [====] 100%"},
			{"message_id": mid, "event": "result", "data": {"code": 0}},
		])
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		lines = [f["data"] for f in _ws_frames(ws) if f["event"] == "line"]
		assert lines == ["Writing: [====] 100%\n"]

	@pytest.mark.asyncio
	async def test_reads_the_exit_status_of_both_terminal_shapes(self):
		# A streamed subprocess reports `code`; a firmware job reports
		# `exit_code`. Reading only one left the other's exit as None, which
		# reads as failure even when the command plainly succeeded.
		for payload in ({"success": True, "code": 0}, {"status": "completed", "exit_code": 0}):
			dash = _FakeWsDashboard(responder=lambda c, mid, a, p=payload: [
				{"message_id": mid, "event": "output", "data": "INFO Configuration is valid!"},
				{"message_id": mid, "event": "result", "data": p},
			])
			client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
			ws = AsyncMock()
			await client._handle_esphome_ws_open(
				ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
			)
			await client._ws_pumps["s1"]
			assert _ws_frames(ws)[-1] == {"event": "exit", "code": 0}, payload

	@pytest.mark.asyncio
	async def test_surfaces_a_refused_command_as_output_then_failure(self):
		dash = _FakeWsDashboard(responder=lambda c, mid, a: [
			{"message_id": mid, "error_code": "not_found", "details": "no such device"},
		])
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "validate", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		frames = _ws_frames(ws)
		assert "no such device" in frames[0]["data"]
		assert frames[-1] == {"event": "exit", "code": 1}

	@pytest.mark.asyncio
	async def test_refuses_a_dashboard_that_demands_authentication(self):
		# Vome holds no dashboard credential, so say that plainly rather than
		# hanging or reporting a generic transport failure.
		dash = _FakeWsDashboard(requires_auth=True)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()

		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "logs", "configuration": "lr.yaml"}
		)
		await client._ws_pumps["s1"]

		closed = _sent_payloads(ws)[-1]
		assert closed["type"] == "ws_close" and "authentication" in closed["reason"]

	async def _run_job(self, responder, *, command="compile", hang=False):
		dash = _FakeWsDashboard(responder=responder, hang_when_empty=hang)
		client = _client(_session_for_ws(dash), esphome_url="http://esp:6052")
		ws = AsyncMock()
		await client._handle_esphome_ws_open(
			ws, "s1", {"command": command, "configuration": "lr.yaml"}
		)
		await asyncio.wait_for(client._ws_pumps["s1"], 5)
		return dash, _ws_frames(ws)

	@pytest.mark.asyncio
	async def test_a_dropped_socket_mid_build_follows_the_same_job_again(self, monkeypatch):
		"""GamlaBio, 21 Oct 2026: eight minutes into an esp-idf rebuild the
		dashboard's /ws closed, the upload reported failure, and the build had
		in fact carried on. The job is followed again on a fresh socket."""
		monkeypatch.setattr(esphome_ws, "FOLLOW_REATTACH_DELAY", 0)

		def first(command, mid, args):
			if command == "firmware/upload":
				return [{"message_id": mid, "result": {"job_id": "j9", "status": "running"}}]
			if command == "firmware/follow_job":
				# Some output, then the queue runs dry: the fake reports CLOSED.
				return [{"message_id": mid, "event": "output", "data": "[94/125] Building C object\n"}]
			return []

		def second(command, mid, args):
			assert command == "firmware/follow_job" and args == {"job_id": "j9"}
			return [
				{"message_id": mid, "event": "output", "data": "Successfully uploaded\n"},
				{"message_id": mid, "event": "result", "data": {"status": "succeeded", "exit_code": 0}},
			]

		dashes = [_FakeWsDashboard(responder=first), _FakeWsDashboard(responder=second)]
		session = AsyncMock(spec=aiohttp.ClientSession)
		session.ws_connect = AsyncMock(side_effect=dashes)
		client = _client(session, esphome_url="http://esp:6052")
		ws = AsyncMock()
		await client._handle_esphome_ws_open(
			ws, "s1", {"command": "upload", "configuration": "frontpath-display.yaml"}
		)
		await asyncio.wait_for(client._ws_pumps["s1"], 5)
		frames = _ws_frames(ws)
		assert frames[0] == {"event": "line", "data": "[94/125] Building C object\n"}
		assert "following the same job again" in frames[1]["data"]
		assert frames[-1] == {"event": "exit", "code": 0}
		assert session.ws_connect.await_count == 2
		assert dashes[0].closed is True

	@pytest.mark.asyncio
	async def test_a_dashboard_that_keeps_dropping_is_reported_after_a_few_tries(self, monkeypatch):
		monkeypatch.setattr(esphome_ws, "FOLLOW_REATTACH_DELAY", 0)

		def dropping(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j8", "status": "running"}}]
			return [{"message_id": mid, "event": "output", "data": "still going\n"}]

		count = esphome_ws.FOLLOW_REATTACH_ATTEMPTS + 1
		session = AsyncMock(spec=aiohttp.ClientSession)
		session.ws_connect = AsyncMock(side_effect=[_FakeWsDashboard(responder=dropping) for _ in range(count)])
		client = _client(session, esphome_url="http://esp:6052")
		ws = AsyncMock()
		await client._handle_esphome_ws_open(ws, "s1", {"command": "compile", "configuration": "lr.yaml"})
		await asyncio.wait_for(client._ws_pumps["s1"], 5)
		closes = [p for p in _sent_payloads(ws) if p.get("type") == "ws_close"]
		assert closes[-1]["code"] == 1011 and "closed the /ws connection" in closes[-1]["reason"]
		assert session.ws_connect.await_count == count

	@pytest.mark.asyncio
	async def test_a_plain_result_carrying_a_failure_is_a_failure(self):
		# A config that fails validation ends its job at once. Reading a plain
		# reply as exit 0 whatever it said turned a failed build into a success.
		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j1", "status": "queued"}}]
			if command == "firmware/follow_job":
				return [{"message_id": mid, "result": {
					"status": "failed", "exit_code": 2, "error": "Configuration is invalid"}}]
			return []

		_dash, frames = await self._run_job(responder)
		assert frames == [
			{"event": "line", "data": "Configuration is invalid\n"},
			{"event": "exit", "code": 2},
		]

	@pytest.mark.asyncio
	async def test_a_silent_follow_asks_the_job_instead_of_waiting_the_ceiling(self, monkeypatch):
		# The follow says nothing at all. Before, that waited the 30-minute build
		# ceiling and the agent reported "timeout" with no error to show.
		monkeypatch.setattr(esphome_ws, "FOLLOW_FIRST_FRAME_TIMEOUT", 0.05)

		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j2", "status": "running"}}]
			if command == "firmware/get_job":
				assert args == {"job_id": "j2"}
				return [{"message_id": mid, "result": {
					"job_id": "j2", "status": "failed", "exit_code": 2,
					"output": ["Failed config\n", "Platform not found: 'sensor.nope'\n"],
				}}]
			return []

		dash, frames = await self._run_job(responder, hang=True)
		assert [f["command"] for f in dash.sent] == [
			"firmware/compile", "firmware/follow_job", "firmware/get_job",
		]
		# The validation error reaches the output, then the real exit status.
		assert frames == [
			{"event": "line", "data": "Failed config\n"},
			{"event": "line", "data": "Platform not found: 'sensor.nope'\n"},
			{"event": "exit", "code": 2},
		]

	@pytest.mark.asyncio
	async def test_a_job_still_queued_keeps_being_followed(self, monkeypatch):
		# Silence from a job queued behind another build is not a failure: the
		# follow carries on and reports the build when it comes.
		monkeypatch.setattr(esphome_ws, "FOLLOW_FIRST_FRAME_TIMEOUT", 0.05)
		follow = {}

		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j3", "status": "queued"}}]
			if command == "firmware/follow_job":
				follow["mid"] = mid
				return []
			if command == "firmware/get_job":
				# Now it starts: the queued answer, then the build on the follow.
				return [
					{"message_id": mid, "result": {"job_id": "j3", "status": "queued"}},
					{"message_id": follow["mid"], "event": "output", "data": "Compiling app..."},
					{"message_id": follow["mid"], "event": "result",
					 "data": {"status": "completed", "exit_code": 0}},
				]
			return []

		_dash, frames = await self._run_job(responder, hang=True)
		assert frames == [
			{"event": "line", "data": "Compiling app...\n"},
			{"event": "exit", "code": 0},
		]

	@pytest.mark.asyncio
	async def test_asking_the_job_does_not_lift_the_ceiling(self, monkeypatch):
		# A job that never starts is asked again and again, but only until the
		# overall silence limit, after which the follow gives up as before.
		monkeypatch.setattr(esphome_ws, "FOLLOW_FIRST_FRAME_TIMEOUT", 0.02)

		def responder(command, mid, args):
			if command == "firmware/get_job":
				return [{"message_id": mid, "result": {"job_id": "j4", "status": "queued"}}]
			return []

		dash = _FakeWsDashboard(responder=responder, hang_when_empty=True)
		session = esphome_ws.EsphomeWsSession(dash)
		message_id = await session._send("firmware/follow_job", {"job_id": "j4"})
		with pytest.raises(asyncio.TimeoutError):
			await session._pump(message_id, AsyncMock(), 0.2, job_id="j4")
		asked = [f for f in dash.sent if f["command"] == "firmware/get_job"]
		assert len(asked) > 1

	@pytest.mark.asyncio
	async def test_a_failed_status_event_is_terminal(self):
		# A lifecycle frame that says the job failed ends the follow, even
		# with no exit code and no ``result`` event behind it.
		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j5", "status": "running"}}]
			return [
				{"message_id": mid, "event": "output", "data": "INFO Reading configuration lr.yaml..."},
				{"message_id": mid, "event": "job_failed", "data": {
					"status": "failed", "exit_code": None, "error": "Invalid YAML syntax"}},
			]

		_dash, frames = await self._run_job(responder)
		assert frames == [
			{"event": "line", "data": "INFO Reading configuration lr.yaml...\n"},
			{"event": "line", "data": "Invalid YAML syntax\n"},
			{"event": "exit", "code": 1},
		]

	@pytest.mark.asyncio
	async def test_a_result_event_with_a_failed_status_never_reads_as_success(self):
		for data in ({"status": "failed", "exit_code": None, "error": None},
					 {"status": "cancelled"},
					 {"status": "failed", "exit_code": 0}):
			def responder(command, mid, args, d=data):
				if command == "firmware/upload":
					return [{"message_id": mid, "result": {"job_id": "j6"}}]
				return [{"message_id": mid, "event": "result", "data": d}]

			_dash, frames = await self._run_job(responder, command="upload")
			assert frames[-1] == {"event": "exit", "code": 1}, data

	@pytest.mark.asyncio
	async def test_a_job_already_over_when_queued_is_reported_without_a_follow(self):
		def responder(command, mid, args):
			return [{"message_id": mid, "result": {
				"job_id": "j7", "status": "failed", "exit_code": 2,
				"output": ["ERROR Error while reading config: Invalid YAML syntax:\n"],
			}}]

		dash, frames = await self._run_job(responder)
		assert [f["command"] for f in dash.sent] == ["firmware/compile"]
		assert frames == [
			{"event": "line", "data": "ERROR Error while reading config: Invalid YAML syntax:\n"},
			{"event": "exit", "code": 2},
		]

	@pytest.mark.asyncio
	async def test_a_follow_that_ends_without_a_verdict_asks_the_job(self):
		# A bare ``result: null`` on a follow is the stream ending, not the job
		# succeeding. The job says how it went.
		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j8", "status": "running"}}]
			if command == "firmware/follow_job":
				return [{"message_id": mid, "result": None}]
			return [{"message_id": mid, "result": {"job_id": "j8", "status": "completed", "exit_code": 0}}]

		dash, frames = await self._run_job(responder)
		assert dash.sent[-1]["command"] == "firmware/get_job"
		assert frames == [{"event": "exit", "code": 0}]

	@pytest.mark.asyncio
	async def test_job_output_lines_are_not_double_spaced(self):
		# Device Builder's job output keeps each line's own newline.
		def responder(command, mid, args):
			if command == "firmware/compile":
				return [{"message_id": mid, "result": {"job_id": "j9", "status": "running"}}]
			return [
				{"message_id": mid, "event": "output", "data": "INFO ESPHome 2026.9.1\n"},
				{"message_id": mid, "event": "result", "data": {"status": "completed", "exit_code": 0}},
			]

		_dash, frames = await self._run_job(responder)
		assert frames[0] == {"event": "line", "data": "INFO ESPHome 2026.9.1\n"}

	@pytest.mark.asyncio
	async def test_routed_from_ws_open_even_when_ui_forwarding_is_off(self):
		# ESPHome streaming is its own target and must not depend on the
		# full-UI forwarding opt-in.
		session = _session_for_ws(_FakeLocalWS())
		client = _client(session, esphome_url="http://esp:6052")
		client._handle_esphome_ws_open = AsyncMock()
		await client._handle_ws_open(
			AsyncMock(),
			{"socketId": "s1", "target": "esphome", "command": "logs",
			 "configuration": "lr.yaml"},
		)
		client._handle_esphome_ws_open.assert_called_once()


@pytest.mark.usefixtures("vome_app")
class TestConfigFiles:
	"""The `files` target — a hosted home has no SSH, so this is the only way
	to reach configuration.yaml from an agent."""

	def _client_with_config(self, tmp_path):
		hass = SimpleNamespace(config=SimpleNamespace(path=lambda *a: str(tmp_path)))
		client = RelayClient(hass, server_id="rly-1", secret="sek", session=AsyncMock())

		async def _executor(fn, *args):
			return fn(*args)

		hass.async_add_executor_job = _executor
		return client

	@pytest.mark.asyncio
	async def test_reads_and_writes_a_config_file(self, tmp_path):
		(tmp_path / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		status, body, error = await client.execute(
			"GET", "/read?path=configuration.yaml", None, "files"
		)
		assert status == 200 and error is None
		assert json.loads(body)["content"] == "homeassistant:\n"

		status, body, error = await client.execute(
			"POST", "/write?path=configuration.yaml", {"content": "homeassistant:\n  name: x\n"}, "files"
		)
		assert status == 200 and error is None
		assert (tmp_path / "configuration.yaml").read_text() == "homeassistant:\n  name: x\n"

	@pytest.mark.asyncio
	async def test_refuses_to_escape_the_config_directory(self, tmp_path):
		outside = tmp_path.parent / "outside.txt"
		outside.write_text("secret", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		for rel in ("../outside.txt", "/etc/passwd", "a/../../outside.txt"):
			status, _body, error = await client.execute("GET", f"/read?path={rel}", None, "files")
			assert status == 0, rel
			assert "outside" in error or "not exist" in error, rel

	@pytest.mark.asyncio
	async def test_a_symlink_out_of_the_directory_is_refused_too(self, tmp_path):
		# Resolving before the containment check is what catches this; a string
		# comparison would pass it straight through.
		target = tmp_path.parent / "escape.yaml"
		target.write_text("secret", encoding="utf-8")
		(tmp_path / "link.yaml").symlink_to(target)
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute("GET", "/read?path=link.yaml", None, "files")
		assert status == 0
		assert "outside" in error

	@pytest.mark.asyncio
	async def test_refuses_home_assistants_internal_storage(self, tmp_path):
		storage = tmp_path / ".storage"
		storage.mkdir()
		(storage / "auth").write_text("{}", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute("GET", "/read?path=.storage/auth", None, "files")
		assert status == 0
		assert "internal storage" in error

	@pytest.mark.asyncio
	async def test_listing_hides_internal_storage(self, tmp_path):
		(tmp_path / ".storage").mkdir()
		(tmp_path / "configuration.yaml").write_text("x", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		_status, body, _error = await client.execute("GET", "/list?path=", None, "files")
		names = [e["name"] for e in json.loads(body)["entries"]]
		assert "configuration.yaml" in names
		assert ".storage" not in names

	@pytest.mark.asyncio
	async def test_refuses_a_file_too_large_to_be_config(self, tmp_path):
		big = tmp_path / "big.bin"
		big.write_text("x" * (2 * 1024 * 1024 + 10), encoding="utf-8")
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute("GET", "/read?path=big.bin", None, "files")
		assert status == 0
		assert "limit" in error

	@pytest.mark.asyncio
	async def test_refuses_a_non_allowlisted_operation(self, tmp_path):
		client = self._client_with_config(tmp_path)
		status, _body, error = await client.execute("POST", "/chmod?path=x", None, "files")
		assert status == 0
		assert "non-allowlisted" in error

	@pytest.mark.asyncio
	async def test_deletes_one_file_and_says_so(self, tmp_path):
		(tmp_path / "packages").mkdir()
		leftover = tmp_path / "packages" / "leftover.yaml"
		leftover.write_text("x: 1\n", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		status, body, error = await client.execute(
			"POST", "/delete?path=packages/leftover.yaml", None, "files"
		)
		assert status == 200 and error is None
		assert json.loads(body) == {"path": "packages/leftover.yaml", "deleted": True}
		assert not leftover.exists()
		assert (tmp_path / "packages").is_dir()

	@pytest.mark.asyncio
	async def test_delete_must_be_a_post(self, tmp_path):
		(tmp_path / "x.yaml").write_text("x", encoding="utf-8")
		client = self._client_with_config(tmp_path)
		status, _body, error = await client.execute("GET", "/delete?path=x.yaml", None, "files")
		assert status == 0 and "POST" in error
		assert (tmp_path / "x.yaml").exists()

	@pytest.mark.asyncio
	async def test_delete_never_removes_a_directory(self, tmp_path):
		(tmp_path / "packages").mkdir()
		(tmp_path / "packages" / "a.yaml").write_text("a", encoding="utf-8")
		client = self._client_with_config(tmp_path)
		for rel in ("packages", ""):
			status, _body, error = await client.execute("POST", f"/delete?path={rel}", None, "files")
			assert status == 0, rel
			assert "directory" in error, rel
		assert (tmp_path / "packages" / "a.yaml").exists()

	@pytest.mark.asyncio
	async def test_delete_refuses_what_home_assistant_needs(self, tmp_path):
		for name in ("configuration.yaml", "secrets.yaml", "home-assistant_v2.db"):
			(tmp_path / name).write_text("x", encoding="utf-8")
		client = self._client_with_config(tmp_path)
		for name in ("configuration.yaml", "secrets.yaml", "home-assistant_v2.db"):
			status, _body, error = await client.execute("POST", f"/delete?path={name}", None, "files")
			assert status == 0, name
			assert "Refusing to delete" in error, name
			assert (tmp_path / name).exists(), name

	@pytest.mark.asyncio
	async def test_a_symlink_cannot_smuggle_out_a_protected_file(self, tmp_path):
		# The name checked is the resolved one, so an innocent-looking link
		# that points at configuration.yaml is refused like the real thing.
		cfg = tmp_path / "configuration.yaml"
		cfg.write_text("homeassistant:\n", encoding="utf-8")
		(tmp_path / "harmless.yaml").symlink_to(cfg)
		client = self._client_with_config(tmp_path)
		status, _body, error = await client.execute("POST", "/delete?path=harmless.yaml", None, "files")
		assert status == 0 and "configuration.yaml" in error
		assert cfg.exists()

	@pytest.mark.asyncio
	async def test_delete_stays_inside_the_config_directory(self, tmp_path):
		outside = tmp_path.parent / "outside.txt"
		outside.write_text("keep", encoding="utf-8")
		storage = tmp_path / ".storage"
		storage.mkdir()
		(storage / "auth").write_text("{}", encoding="utf-8")
		client = self._client_with_config(tmp_path)
		for rel, why in (("../outside.txt", "outside"), (".storage/auth", "internal storage")):
			status, _body, error = await client.execute("POST", f"/delete?path={rel}", None, "files")
			assert status == 0 and why in error, rel
		assert outside.exists() and (storage / "auth").exists()

	@pytest.mark.asyncio
	async def test_deleting_a_missing_file_says_so(self, tmp_path):
		client = self._client_with_config(tmp_path)
		status, _body, error = await client.execute("POST", "/delete?path=nope.yaml", None, "files")
		assert status == 0 and "does not exist" in error

	@pytest.mark.asyncio
	async def test_a_failed_write_cannot_truncate_the_original(self, tmp_path):
		# Home Assistant will not start without a readable configuration.yaml,
		# so a half-written one is worse than a rejected write.
		cfg = tmp_path / "configuration.yaml"
		cfg.write_text("homeassistant:\n", encoding="utf-8")
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute(
			"POST", "/write?path=configuration.yaml", {"content": 123}, "files"
		)
		assert status == 0 and "content" in error
		assert cfg.read_text() == "homeassistant:\n"

	@pytest.mark.asyncio
	async def test_writes_and_reads_binary_content_via_base64(self, tmp_path):
		# A packaged asset (an icon, a compiled data pack) is not UTF-8, so the
		# default text path can't carry it — this is the deliberate opt-in.
		client = self._client_with_config(tmp_path)
		raw = bytes(range(256))
		encoded = base64.b64encode(raw).decode("ascii")

		status, body, error = await client.execute(
			"POST", "/write?path=assets/pack.bin", {"content": encoded, "encoding": "base64"}, "files"
		)
		assert status == 200 and error is None
		assert json.loads(body)["bytes"] == len(raw)
		assert (tmp_path / "assets" / "pack.bin").read_bytes() == raw

		status, body, error = await client.execute(
			"GET", "/read?path=assets/pack.bin&encoding=base64", None, "files"
		)
		assert status == 200 and error is None
		read_back = json.loads(body)
		assert read_back["encoding"] == "base64"
		assert base64.b64decode(read_back["content"]) == raw

	@pytest.mark.asyncio
	async def test_reading_a_binary_file_as_text_gives_a_helpful_error(self, tmp_path):
		(tmp_path / "pack.bin").write_bytes(bytes([0xFF, 0xFE, 0x00, 0x01]))
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute("GET", "/read?path=pack.bin", None, "files")
		assert status == 0
		assert "not UTF-8" in error
		assert "encoding=base64" in error

	@pytest.mark.asyncio
	async def test_rejects_invalid_base64_on_write(self, tmp_path):
		client = self._client_with_config(tmp_path)

		status, _body, error = await client.execute(
			"POST", "/write?path=pack.bin", {"content": "not-valid-base64!!", "encoding": "base64"}, "files"
		)
		assert status == 0
		assert "base64" in error.lower()
		assert not (tmp_path / "pack.bin").exists()

	@pytest.mark.asyncio
	async def test_binary_size_cap_is_checked_on_decoded_bytes_not_the_base64_string(self, tmp_path):
		# Base64 inflates size by ~33%: a payload just under the 2 MiB cap
		# produces an encoded string well *over* it, so the check must run
		# against the decoded bytes or this legitimate write would be refused.
		raw = b"x" * (2 * 1024 * 1024 - 100)
		encoded = base64.b64encode(raw).decode("ascii")
		assert len(encoded) > 2 * 1024 * 1024
		client = self._client_with_config(tmp_path)

		status, body, error = await client.execute(
			"POST", "/write?path=pack.bin", {"content": encoded, "encoding": "base64"}, "files"
		)
		assert status == 200 and error is None
		assert json.loads(body)["bytes"] == len(raw)


@pytest.mark.usefixtures("vome_app")
class TestMoveAndMediaFiles:
	"""``/move`` renames one config file under delete's rules; ``/media_list``
	and ``/media_read`` are read-only views of Home Assistant's media folder."""

	def _client(self, config_dir, media_dirs=None):
		config_dir.mkdir(exist_ok=True)
		config = SimpleNamespace(path=lambda *a: str(config_dir.joinpath(*a)))
		if media_dirs is not None:
			config.media_dirs = media_dirs
		hass = SimpleNamespace(config=config)

		async def _executor(fn, *args):
			return fn(*args)

		hass.async_add_executor_job = _executor
		return RelayClient(hass, server_id="rly-1", secret="sek", session=AsyncMock())

	async def _move(self, client, src, dst, overwrite=None, method="POST"):
		path = f"/move?path={src}&to={dst}"
		if overwrite is not None:
			path += f"&overwrite={overwrite}"
		return await client.execute(method, path, None, "files")

	# ── /move ───────────────────────────────────────────────────────────────

	@pytest.mark.asyncio
	async def test_moves_a_file_and_creates_missing_folders(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "old.yaml").write_text("a: 1\n", encoding="utf-8")
		client = self._client(cfg)

		status, body, error = await self._move(client, "old.yaml", "packages/new/kept.yaml")
		assert status == 200 and error is None
		assert json.loads(body) == {
			"path": "old.yaml", "to": "packages/new/kept.yaml", "moved": True,
		}
		assert not (cfg / "old.yaml").exists()
		assert (cfg / "packages" / "new" / "kept.yaml").read_text() == "a: 1\n"

	@pytest.mark.asyncio
	async def test_move_must_be_a_post(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "a.yaml").write_text("a", encoding="utf-8")
		client = self._client(cfg)
		status, _body, error = await self._move(client, "a.yaml", "b.yaml", method="GET")
		assert status == 0 and "POST" in error
		assert (cfg / "a.yaml").exists() and not (cfg / "b.yaml").exists()

	@pytest.mark.asyncio
	async def test_move_needs_a_destination(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "a.yaml").write_text("a", encoding="utf-8")
		client = self._client(cfg)
		for path in ("/move?path=a.yaml", "/move?path=a.yaml&to=", "/move?path=a.yaml&to=/"):
			status, _body, error = await client.execute("POST", path, None, "files")
			assert status == 0 and "destination" in error, path
		assert (cfg / "a.yaml").exists()

	@pytest.mark.asyncio
	async def test_move_refuses_to_replace_unless_told_to(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "a.yaml").write_text("new", encoding="utf-8")
		(cfg / "b.yaml").write_text("old", encoding="utf-8")
		client = self._client(cfg)

		for overwrite in (None, "0"):
			status, _body, error = await self._move(client, "a.yaml", "b.yaml", overwrite)
			assert status == 0 and "overwrite=1" in error
			assert (cfg / "b.yaml").read_text() == "old"

		status, _body, error = await self._move(client, "a.yaml", "b.yaml", "1")
		assert status == 200 and error is None
		assert (cfg / "b.yaml").read_text() == "new" and not (cfg / "a.yaml").exists()

	@pytest.mark.asyncio
	async def test_move_never_takes_or_replaces_a_directory(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "packages").mkdir()
		(cfg / "packages" / "p.yaml").write_text("p", encoding="utf-8")
		(cfg / "a.yaml").write_text("a", encoding="utf-8")
		client = self._client(cfg)

		status, _body, error = await self._move(client, "packages", "elsewhere")
		assert status == 0 and "directory" in error
		status, _body, error = await self._move(client, "", "elsewhere")
		assert status == 0 and "directory" in error
		# Not even with overwrite: a directory is never the thing replaced.
		status, _body, error = await self._move(client, "a.yaml", "packages", "1")
		assert status == 0 and "directory" in error
		assert (cfg / "packages" / "p.yaml").exists() and (cfg / "a.yaml").exists()

	@pytest.mark.asyncio
	async def test_move_refuses_what_home_assistant_needs_either_way(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "configuration.yaml").write_text("homeassistant:\n", encoding="utf-8")
		(cfg / "draft.yaml").write_text("broken: [", encoding="utf-8")
		client = self._client(cfg)

		status, _body, error = await self._move(client, "configuration.yaml", "old.yaml")
		assert status == 0 and "Refusing to move configuration.yaml" in error
		status, _body, error = await self._move(client, "draft.yaml", "configuration.yaml", "1")
		assert status == 0 and "Refusing to replace configuration.yaml" in error
		# Not existing yet is no way round it: secrets.yaml is never created by a move.
		status, _body, error = await self._move(client, "draft.yaml", "secrets.yaml")
		assert status == 0 and "secrets.yaml" in error
		assert (cfg / "configuration.yaml").read_text() == "homeassistant:\n"
		assert (cfg / "draft.yaml").exists() and not (cfg / "secrets.yaml").exists()

	@pytest.mark.asyncio
	async def test_a_symlink_cannot_smuggle_a_protected_file_through_a_move(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		real = cfg / "configuration.yaml"
		real.write_text("homeassistant:\n", encoding="utf-8")
		(cfg / "harmless.yaml").symlink_to(real)
		(cfg / "draft.yaml").write_text("x", encoding="utf-8")
		(cfg / "pointer.yaml").symlink_to(real)
		client = self._client(cfg)

		status, _body, error = await self._move(client, "harmless.yaml", "gone.yaml")
		assert status == 0 and "configuration.yaml" in error
		status, _body, error = await self._move(client, "draft.yaml", "pointer.yaml", "1")
		assert status == 0 and "configuration.yaml" in error
		assert real.read_text() == "homeassistant:\n"

	@pytest.mark.asyncio
	async def test_move_stays_inside_the_config_directory(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "a.yaml").write_text("a", encoding="utf-8")
		(cfg / ".storage").mkdir()
		(cfg / ".storage" / "auth").write_text("{}", encoding="utf-8")
		outside = tmp_path / "outside.txt"
		outside.write_text("keep", encoding="utf-8")
		(cfg / "out-link").symlink_to(tmp_path)
		client = self._client(cfg)

		for src, dst, why in (
			("a.yaml", "../stolen.yaml", "outside"),
			("a.yaml", "out-link/stolen.yaml", "outside"),
			("../outside.txt", "in.txt", "outside"),
			("a.yaml", ".storage/auth", "internal storage"),
			(".storage/auth", "auth.json", "internal storage"),
		):
			status, _body, error = await self._move(client, src, dst, "1")
			assert status == 0 and why in error, (src, dst)
		assert (cfg / "a.yaml").exists() and outside.read_text() == "keep"
		assert not (tmp_path / "stolen.yaml").exists()
		assert (cfg / ".storage" / "auth").read_text() == "{}"

	@pytest.mark.asyncio
	async def test_moving_a_missing_file_says_so(self, tmp_path):
		client = self._client(tmp_path / "config")
		status, _body, error = await self._move(client, "nope.yaml", "b.yaml")
		assert status == 0 and "does not exist" in error

	@pytest.mark.asyncio
	async def test_moving_a_file_onto_itself_is_refused(self, tmp_path):
		cfg = tmp_path / "config"
		cfg.mkdir()
		(cfg / "a.yaml").write_text("a", encoding="utf-8")
		client = self._client(cfg)
		status, _body, error = await self._move(client, "a.yaml", "./a.yaml", "1")
		assert status == 0 and "same file" in error
		assert (cfg / "a.yaml").read_text() == "a"

	# ── /media_list, /media_read ────────────────────────────────────────────

	def _media_client(self, tmp_path):
		media = tmp_path / "media"
		media.mkdir()
		return self._client(tmp_path / "config", {"local": str(media)}), media

	@pytest.mark.asyncio
	async def test_lists_and_reads_the_media_folder(self, tmp_path):
		client, media = self._media_client(tmp_path)
		(media / "snapshots").mkdir()
		(media / "snapshots" / "door.jpg").write_bytes(b"\xff\xd8jpeg")
		(media / "notes.txt").write_text("hello", encoding="utf-8")

		status, body, error = await client.execute("GET", "/media_list?path=", None, "files")
		assert status == 200 and error is None
		listing = json.loads(body)
		assert listing["path"] == "" and listing["truncated"] is False
		assert [(e["name"], e["is_dir"]) for e in listing["entries"]] == [
			("snapshots", True), ("notes.txt", False),
		]

		status, body, error = await client.execute(
			"GET", "/media_list?path=snapshots", None, "files"
		)
		assert json.loads(body)["entries"][0]["path"] == "snapshots/door.jpg"

		status, body, error = await client.execute(
			"GET", "/media_read?path=snapshots/door.jpg&encoding=base64", None, "files"
		)
		assert status == 200 and error is None
		read = json.loads(body)
		assert read["encoding"] == "base64" and base64.b64decode(read["content"]) == b"\xff\xd8jpeg"

		status, body, error = await client.execute("GET", "/media_read?path=notes.txt", None, "files")
		assert json.loads(body) == {"path": "notes.txt", "content": "hello", "encoding": "utf8"}

	@pytest.mark.asyncio
	async def test_media_is_read_only(self, tmp_path):
		client, media = self._media_client(tmp_path)
		(media / "a.txt").write_text("a", encoding="utf-8")
		for path in ("/media_list?path=", "/media_read?path=a.txt"):
			status, _body, error = await client.execute("POST", path, {"content": "x"}, "files")
			assert status == 0 and "read-only" in error, path
		assert (media / "a.txt").read_text() == "a"

	@pytest.mark.asyncio
	async def test_media_stays_inside_the_media_folder(self, tmp_path):
		client, media = self._media_client(tmp_path)
		cfg = tmp_path / "config"
		(cfg / "secrets.yaml").write_text("api: sk-1\n", encoding="utf-8")
		(media / "link.yaml").symlink_to(cfg / "secrets.yaml")
		(media / "up").symlink_to(tmp_path)

		for path in (
			"/media_read?path=../config/secrets.yaml",
			"/media_read?path=link.yaml",
			"/media_read?path=up/config/secrets.yaml",
			"/media_list?path=..",
			"/media_list?path=up",
			"/media_read?path=/etc/passwd",
		):
			status, _body, error = await client.execute("GET", path, None, "files")
			assert status == 0, path
			assert "outside the Home Assistant media folder" in error or "not exist" in error, path

	@pytest.mark.asyncio
	async def test_media_read_has_its_own_size_cap(self, tmp_path):
		client, media = self._media_client(tmp_path)
		# Above the 2 MiB config cap but under the media one: fine.
		(media / "ok.bin").write_bytes(b"x" * (3 * 1024 * 1024))
		(media / "big.bin").write_bytes(b"x" * (FILES_MAX_MEDIA_READ_BYTES + 1))

		status, _body, error = await client.execute(
			"GET", "/media_read?path=ok.bin&encoding=base64", None, "files"
		)
		assert status == 200 and error is None
		status, _body, error = await client.execute(
			"GET", "/media_read?path=big.bin&encoding=base64", None, "files"
		)
		assert status == 0 and str(FILES_MAX_MEDIA_READ_BYTES) in error and "one message" in error

	@pytest.mark.asyncio
	async def test_media_cap_fits_a_relay_frame_after_base64_and_json(self):
		# The whole read crosses the relay as one message, like a camera still.
		assert FILES_MAX_MEDIA_READ_BYTES * 4 / 3 + 1024 < RELAY_RPC_MAX_BINARY_BYTES

	@pytest.mark.asyncio
	async def test_no_media_folder_is_a_clear_error(self, tmp_path):
		client = self._client(tmp_path / "config", {"local": str(tmp_path / "missing")})
		status, _body, error = await client.execute("GET", "/media_list?path=", None, "files")
		assert status == 0 and "no media folder" in error

	@pytest.mark.asyncio
	async def test_media_folder_defaults_like_home_assistant(self, tmp_path):
		# No media_dirs at all (an older or stub config): <config>/media, which
		# is Home Assistant's own default outside a container.
		cfg = tmp_path / "config"
		(cfg / "media").mkdir(parents=True)
		(cfg / "media" / "a.mp3").write_bytes(b"ID3")
		client = self._client(cfg)
		status, body, error = await client.execute("GET", "/media_list?path=", None, "files")
		assert status == 200 and error is None
		assert [e["name"] for e in json.loads(body)["entries"]] == ["a.mp3"]

	@pytest.mark.asyncio
	async def test_media_listing_is_capped(self, tmp_path):
		client, media = self._media_client(tmp_path)
		for i in range(FILES_MAX_ENTRIES + 5):
			(media / f"f{i:04d}.jpg").write_bytes(b"")
		status, body, _error = await client.execute("GET", "/media_list?path=", None, "files")
		listing = json.loads(body)
		assert status == 200 and listing["truncated"] is True
		assert len(listing["entries"]) == FILES_MAX_ENTRIES


class TestNamedMediaDirs:
	"""A ``media_dirs:`` folder is reached by its key, as Home Assistant shows it.

	GamlaBio, 20 Oct 2026: ``frontpath: /config/frontpath_snapshots`` is a media
	source of its own in HA's Media panel, so ``frontpath/<photo>.jpg`` is the
	path an agent asks for, and it resolved under /media and failed.
	"""

	def _client(self, tmp_path, with_local_frontpath=False):
		media = tmp_path / "media"
		media.mkdir()
		snaps = tmp_path / "config" / "frontpath_snapshots"
		snaps.mkdir(parents=True)
		(snaps / "web-1.jpg").write_bytes(b"\xff\xd8night")
		(media / "door.jpg").write_bytes(b"\xff\xd8door")
		if with_local_frontpath:
			(media / "frontpath").mkdir()
			(media / "frontpath" / "old.jpg").write_bytes(b"\xff\xd8old")
		dirs = {"local": str(media), "frontpath": str(snaps), "gone": str(tmp_path / "nope")}
		return TestMoveAndMediaFiles._client(None, tmp_path / "config", dirs)

	@pytest.mark.asyncio
	async def test_a_named_folder_is_read_by_its_key(self, tmp_path):
		client = self._client(tmp_path)
		status, body, error = await client.execute(
			"GET", "/media_read?path=frontpath/web-1.jpg&encoding=base64", None, "files")
		assert status == 200 and error is None
		payload = json.loads(body)
		assert payload["path"] == "frontpath/web-1.jpg"
		assert base64.b64decode(payload["content"]) == b"\xff\xd8night"

	@pytest.mark.asyncio
	async def test_the_root_listing_shows_the_named_folders_and_they_list(self, tmp_path):
		client = self._client(tmp_path)
		_s, body, _e = await client.execute("GET", "/media_list?path=", None, "files")
		entries = {e["name"]: e for e in json.loads(body)["entries"]}
		assert entries["frontpath"] == {"name": "frontpath", "path": "frontpath", "is_dir": True,
		                                "size": None, "media_dir": True}
		assert "door.jpg" in entries and "gone" not in entries
		_s, body, _e = await client.execute("GET", "/media_list?path=frontpath", None, "files")
		listing = json.loads(body)
		assert listing["path"] == "frontpath"
		assert [e["path"] for e in listing["entries"]] == ["frontpath/web-1.jpg"]

	@pytest.mark.asyncio
	async def test_a_real_subfolder_of_the_same_name_still_wins(self, tmp_path):
		client = self._client(tmp_path, with_local_frontpath=True)
		status, body, _e = await client.execute(
			"GET", "/media_read?path=frontpath/old.jpg&encoding=base64", None, "files")
		assert status == 200 and json.loads(body)["path"] == "frontpath/old.jpg"

	@pytest.mark.asyncio
	async def test_a_named_folder_cannot_be_escaped(self, tmp_path):
		client = self._client(tmp_path)
		status, _body, error = await client.execute(
			"GET", "/media_read?path=frontpath/../../configuration.yaml", None, "files")
		assert status == 0 and "outside the frontpath media folder" in error


class TestListingPastTheCap:
	"""The pattern and the order apply to the whole folder, then the page is cut.

	GamlaBio, 7 Dec 2026: frontpath_snapshots holds thousands of photos, the
	listing stopped at the first 500 by name, and a glob only filtered those,
	so that day's photos could not be found by listing at all.
	"""

	def _snapshots(self, tmp_path, count=FILES_MAX_ENTRIES + 300):
		media = tmp_path / "media"
		media.mkdir()
		snaps = tmp_path / "config" / "frontpath_snapshots"
		snaps.mkdir(parents=True)
		for i in range(count):
			f = snaps / f"web-{i:05d}.jpg"
			f.write_bytes(b"x" * 3)
			os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))
		(snaps / "today-1.png").write_bytes(b"png")
		os.utime(snaps / "today-1.png", (1_600_000_000, 1_600_000_000))
		dirs = {"local": str(media), "frontpath": str(snaps)}
		return TestMoveAndMediaFiles._client(None, tmp_path / "config", dirs), snaps

	async def _list(self, client, portion, query):
		status, body, error = await client.execute("GET", f"{portion}?{query}", None, "files")
		assert status == 200, error
		return json.loads(body)

	@pytest.mark.asyncio
	async def test_a_glob_finds_files_past_the_first_500(self, tmp_path):
		client, _snaps = self._snapshots(tmp_path)
		listing = await self._list(client, "/media_list", "path=frontpath&glob=web-0079*.jpg")
		assert [e["name"] for e in listing["entries"]] == [f"web-0079{i}.jpg" for i in range(10)]
		assert listing["total_entries"] == 10 and listing["truncated"] is False
		assert listing["entries"][0]["path"] == "frontpath/web-00790.jpg"

	@pytest.mark.asyncio
	async def test_newest_first_puts_the_latest_on_the_first_page(self, tmp_path):
		client, _snaps = self._snapshots(tmp_path)
		listing = await self._list(client, "/media_list", "path=frontpath&sort=newest&limit=3")
		names = [e["name"] for e in listing["entries"]]
		last = FILES_MAX_ENTRIES + 299
		assert names == [f"web-{last:05d}.jpg", f"web-{last - 1:05d}.jpg", f"web-{last - 2:05d}.jpg"]
		assert listing["entries"][0]["modified"].endswith("Z")
		assert listing["total_entries"] == FILES_MAX_ENTRIES + 301
		assert listing["truncated"] is True and listing["next_offset"] == 3
		oldest = await self._list(client, "/media_list", "path=frontpath&sort=oldest&limit=1")
		assert oldest["entries"][0]["name"] == "today-1.png"

	@pytest.mark.asyncio
	async def test_offset_pages_through_and_the_last_page_says_so(self, tmp_path):
		client, _snaps = self._snapshots(tmp_path, count=12)
		first = await self._list(client, "/media_list", "path=frontpath&limit=5")
		rest = await self._list(client, "/media_list", f"path=frontpath&offset={first['next_offset']}&limit=500")
		assert len(first["entries"]) + len(rest["entries"]) == 13
		assert rest["truncated"] is False and "next_offset" not in rest
		assert first["total_bytes"] == 12 * 3 + 3

	@pytest.mark.asyncio
	async def test_the_named_folders_lead_an_unfiltered_root_listing_only(self, tmp_path):
		client, _snaps = self._snapshots(tmp_path, count=1)
		root = await self._list(client, "/media_list", "path=")
		assert root["entries"][0]["name"] == "frontpath" and root["total_entries"] == 1
		matched = await self._list(client, "/media_list", "path=&glob=*.jpg")
		assert matched["entries"] == []

	@pytest.mark.asyncio
	async def test_the_config_listing_filters_the_whole_folder_and_hides_storage(self, tmp_path):
		cfg = tmp_path / "config"
		(cfg / ".storage").mkdir(parents=True)
		snaps = cfg / "frontpath_snapshots"
		snaps.mkdir()
		for i in range(FILES_MAX_ENTRIES + 50):
			(snaps / f"a-{i:05d}.jpg").write_bytes(b"")
		(snaps / "zz-wanted.jpg").write_bytes(b"")
		client = TestMoveAndMediaFiles._client(None, cfg)
		listing = await self._list(client, "/list", "path=frontpath_snapshots&glob=zz-*")
		assert [e["path"] for e in listing["entries"]] == ["frontpath_snapshots/zz-wanted.jpg"]
		by_path = await self._list(client, "/list", "path=frontpath_snapshots&glob=frontpath_snapshots/zz-*")
		assert by_path["total_entries"] == 1
		root = await self._list(client, "/list", "path=&glob=.*")
		assert ".storage" not in [e["name"] for e in root["entries"]]

	@pytest.mark.asyncio
	async def test_bad_arguments_are_refused_plainly(self, tmp_path):
		client, _snaps = self._snapshots(tmp_path, count=1)
		for query, words in (
			("path=frontpath&sort=size", "sort must be"),
			("path=frontpath&limit=501", "limit 1-500"),
			("path=frontpath&offset=-1", "whole numbers"),
			("path=frontpath&glob=" + "x" * 201, "longer than"),
		):
			status, _body, error = await client.execute("GET", f"/media_list?{query}", None, "files")
			assert status == 0 and words in error, query

	def test_the_glob_rules_match_the_mcps(self):
		from custom_components.vomesync.file_ops import glob_regex
		assert glob_regex("*.YAML").match("a.yaml")
		assert not glob_regex("*.yaml").match("dir/a.yaml")
		assert glob_regex("**/*.yaml").match("a.yaml") and glob_regex("**/*.yaml").match("x/y/a.yaml")
		assert glob_regex("{a,b}.txt").match("b.txt") and not glob_regex("{a,b}.txt").match("c.txt")
		assert glob_regex("a[1].txt").match("a[1].txt") and not glob_regex("a[1].txt").match("a1.txt")
		assert glob_regex("web-?.jpg").match("web-1.jpg") and not glob_regex("web-?.jpg").match("web-10.jpg")


# ── Access-event reporting (the home's own failed-login notifications) ──────

class TestSendAccessEvents:
	@pytest.mark.asyncio
	async def test_returns_false_when_the_relay_is_down(self):
		client = _client(AsyncMock())
		client._ws = None
		assert await client.send_access_events([{"event": "login_failed"}]) is False

	@pytest.mark.asyncio
	async def test_returns_false_for_an_empty_batch(self):
		client = _client(AsyncMock())
		client._ws = object()
		assert await client.send_access_events([]) is False

	@pytest.mark.asyncio
	async def test_returns_true_once_the_send_succeeds(self):
		client = _client(AsyncMock())
		client._ws = object()
		client._send = AsyncMock()
		assert await client.send_access_events([{"event": "login_failed"}]) is True
		client._send.assert_awaited_once()

	@pytest.mark.asyncio
	async def test_returns_false_rather_than_raise_when_the_send_fails(self):
		client = _client(AsyncMock())
		client._ws = object()
		client._send = AsyncMock(side_effect=RuntimeError("socket closed"))
		assert await client.send_access_events([{"event": "login_failed"}]) is False


# ── WebSocket error codes (they are strings, not numbers) ──────────────────

class TestWsErrorStatus:
	"""Home Assistant reports WebSocket failures with a string code.

	`int(err["code"])` raised ValueError on every one of them. That escaped the
	per-request handler and reached the reconnect loop, so an unsupported
	command tore down the whole tunnel rather than failing the one call --
	which is what made remote access flap while an add-on update was running.
	"""

	@pytest.mark.parametrize(
		"code,expected",
		[
			("unknown_command", 400),
			("unknown_error", 500),
			("not_found", 404),
			("unauthorized", 401),
			("not_allowed", 403),
			("timeout", 504),
			("home_assistant_error", 500),
		],
	)
	def test_home_assistants_own_codes_map_to_a_status(self, code, expected):
		assert rc._ws_error_status({"code": code}) == expected

	def test_a_code_nobody_has_seen_yet_does_not_raise(self):
		# The whole point: an unrecognised code must degrade, never raise.
		assert rc._ws_error_status({"code": "some_future_code"}) == 400

	def test_a_numeric_code_is_still_usable(self):
		assert rc._ws_error_status({"code": 404}) == 404
		assert rc._ws_error_status({"code": "409"}) == 409

	def test_a_nonsense_status_is_not_passed_through(self):
		assert rc._ws_error_status({"code": 99}) == 400
		assert rc._ws_error_status({"code": 700}) == 400

	def test_a_bool_is_not_a_status(self):
		# bool subclasses int, so True would otherwise sail through as 1.
		assert rc._ws_error_status({"code": True}) == 400

	def test_a_missing_or_malformed_payload_is_a_bad_request(self):
		assert rc._ws_error_status({}) == 400
		assert rc._ws_error_status(None) == 400
		assert rc._ws_error_status("not a dict") == 400
		assert rc._ws_error_status({"code": None}) == 400


class TestRpcFailureIsContained:
	"""One bad request must not take the tunnel down with it."""

	@pytest.mark.asyncio
	async def test_a_raising_execute_answers_the_request_instead_of_escaping(self):
		client = _client(AsyncMock())
		client.execute = AsyncMock(side_effect=ValueError("boom"))
		sent = []

		async def _send(ws, payload):
			sent.append(payload)

		client._send = _send

		# Must not raise: anything escaping here reaches the reconnect loop.
		await client._handle_rpc(MagicMock(), {"requestId": "r1", "method": "GET"})

		assert len(sent) == 1
		assert sent[0]["requestId"] == "r1"
		assert sent[0]["status"] == 0
		assert "boom" in sent[0]["error"]

	@pytest.mark.asyncio
	async def test_cancellation_still_propagates(self):
		client = _client(AsyncMock())
		client.execute = AsyncMock(side_effect=asyncio.CancelledError())
		client._send = AsyncMock()

		with pytest.raises(asyncio.CancelledError):
			await client._handle_rpc(MagicMock(), {"requestId": "r1"})



class TestBinaryOverTheRelay:
	"""A camera still could not cross the relay: execute() read every body
	with resp.text(), which raises on a JPEG."""

	@pytest.mark.asyncio
	async def test_base64_returns_the_bytes_and_their_type(self):
		import base64 as b64
		import json as js
		jpeg = b"\xff\xd8\xff\xe0 not text \x00\x9c\xff\xd9"
		session, resp = _mock_session_for_forward(status=200, body=jpeg)
		resp.headers = {"Content-Type": "image/jpeg"}
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, body, error = await client.execute(
			"GET", "/api/camera_proxy/camera.door?width=1024", None, expect="base64")
		assert status == 200 and error is None
		decoded = js.loads(body)
		assert decoded["content_type"] == "image/jpeg"
		assert b64.b64decode(decoded["base64"]) == jpeg

	@pytest.mark.asyncio
	async def test_text_stays_text_without_it(self):
		session, _ = _mock_session_with_response(status=200, text='{"ok": true}')
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, body, _ = await client.execute("GET", "/api/states", None)
		assert body == '{"ok": true}'

	@pytest.mark.asyncio
	async def test_an_oversized_body_is_refused_not_sent(self, monkeypatch):
		monkeypatch.setattr(rc, "RELAY_RPC_MAX_BINARY_BYTES", 4)
		session, resp = _mock_session_for_forward(status=200, body=b"12345")
		resp.headers = {"Content-Type": "image/jpeg"}
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, body, error = await client.execute(
			"GET", "/api/camera_proxy/camera.door", None, expect="base64")
		assert status == 0 and body is None and "too large" in error

	@pytest.mark.asyncio
	async def test_the_rpc_handler_passes_expect_through(self):
		client = _client(AsyncMock(spec=aiohttp.ClientSession), local_token="llt")
		seen = {}

		async def fake_execute(method, path, body, target=None, *, expect=None, timeout=None):
			seen["expect"] = expect
			return 200, "{}", None
		client.execute = fake_execute
		client._send = AsyncMock()
		await client._handle_rpc(None, {"requestId": "r1", "method": "GET",
		                                "path": "/api/camera_proxy/camera.door", "expect": "base64"})
		assert seen["expect"] == "base64"


class TestStatesWatch:
	"""A dashboard's live states over the relay: the entities the portal names,
	read through Home Assistant's own events, never a way to change anything."""

	def _hass(self, states):
		return SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: states.get(entity_id)), data={})

	@pytest.mark.asyncio
	async def test_accepts_only_entity_ids(self, monkeypatch):
		import homeassistant.helpers.event as event_helpers
		tracked = []
		monkeypatch.setattr(event_helpers, "async_track_state_change_event", lambda hass, ids, cb: tracked.append(ids) or (lambda: None))
		client = RelayClient(self._hass({}), server_id="rly-1", secret="sek", session=AsyncMock())
		ws = AsyncMock()
		await client._handle_states_ws_open(ws, "w1", {"entity_ids": ["../etc/passwd", "light kitchen", 42, ""]})
		assert _sent_payloads(ws)[0]["type"] == "ws_close"
		assert tracked == []

	@pytest.mark.asyncio
	async def test_sends_a_snapshot_then_each_change_and_stops_when_closed(self, monkeypatch):
		import homeassistant.helpers.event as event_helpers
		from datetime import datetime, timezone
		subscribed = {}

		def track(hass, ids, cb):
			subscribed["ids"] = ids
			subscribed["cb"] = cb
			subscribed["stopped"] = False
			return lambda: subscribed.update(stopped=True)

		monkeypatch.setattr(event_helpers, "async_track_state_change_event", track)
		now = datetime(2026, 10, 3, tzinfo=timezone.utc)
		light = SimpleNamespace(state="on", attributes={"brightness": 178}, last_changed=now)
		client = RelayClient(self._hass({"light.kitchen_2": light}), server_id="rly-1", secret="sek", session=AsyncMock())
		ws = AsyncMock()
		await client._handle_states_ws_open(ws, "w1", {"entity_ids": ["light.kitchen_2", "light.kitchen_2", "switch.gone"]})
		assert subscribed["ids"] == ["light.kitchen_2", "switch.gone"]
		sent = _sent_payloads(ws)
		assert sent[0]["type"] == "ws_open_ack"
		snapshot = json.loads(sent[1]["text"])
		assert snapshot["event"] == "snapshot"
		assert snapshot["states"][0]["state"] == "on" and snapshot["states"][1]["state"] is None

		off = SimpleNamespace(state="off", attributes={}, last_changed=now)
		subscribed["cb"](SimpleNamespace(data={"entity_id": "light.kitchen_2", "new_state": off}))
		await asyncio.sleep(0.05)
		change = json.loads(_sent_payloads(ws)[2]["text"])
		assert change["event"] == "states" and change["states"][0]["state"] == "off"

		await client._teardown_tunnel("w1")
		assert subscribed["stopped"] is True


class TestWsReplyTimeout:
	"""A supervisor/api command's own timeout is waited for (gap notes, 16 Oct)."""

	def test_plain_command_waits_the_usual_time(self):
		assert rc._ws_reply_timeout({"type": "config/area_registry/list"}) == rc.RELAY_RPC_TIMEOUT

	def test_add_on_stop_waits_what_it_asked_plus_a_margin(self):
		command = {"type": "supervisor/api", "endpoint": "/addons/x/stop", "method": "post", "timeout": 50}
		assert rc._ws_reply_timeout(command) == 55

	def test_never_past_the_relay_ceiling_and_ignores_nonsense(self):
		assert rc._ws_reply_timeout({"type": "x", "timeout": 600}) == rc.RELAY_WS_MAX_REPLY_TIMEOUT
		assert rc._ws_reply_timeout({"type": "x", "timeout": 1}) == rc.RELAY_RPC_TIMEOUT
		assert rc._ws_reply_timeout({"type": "x", "timeout": True}) == rc.RELAY_RPC_TIMEOUT
		assert rc._ws_reply_timeout({"type": "x", "timeout": "50"}) == rc.RELAY_RPC_TIMEOUT


class TestCoreCallTimeout:
	"""A relayed service call waits what the portal says it will (21 Oct 2026):
	ai_task.generate_data with an image needs longer than the old fixed wait."""

	def test_the_portal_s_wait_is_honoured_within_bounds(self):
		assert rc._core_call_timeout(None) == rc.RELAY_RPC_TIMEOUT
		assert rc._core_call_timeout(15) == rc.RELAY_RPC_TIMEOUT
		assert rc._core_call_timeout(50) == 50
		assert rc._core_call_timeout(600) == rc.RELAY_WS_MAX_REPLY_TIMEOUT
		assert rc._core_call_timeout(True) == rc.RELAY_RPC_TIMEOUT
		assert rc._core_call_timeout("50") == rc.RELAY_RPC_TIMEOUT

	def test_the_rpc_handler_passes_it_through(self):
		import inspect
		source = inspect.getsource(rc.RelayClient._handle_rpc)
		assert 'timeout=data.get("timeout")' in source


class TestNoCredentialMintingOverWebSocket:
	"""October 2026 sweep: the portal classed ``auth/long_lived_access_token``
	as a read.  The home refuses every ``auth/*`` command itself, so a portal
	that gets the scope wrong still cannot hand out a token that works on
	this Home Assistant without Vome in the middle."""

	@pytest.mark.asyncio
	@pytest.mark.parametrize("cmd", ["auth/long_lived_access_token", "auth/sign_path"])
	async def test_auth_commands_are_refused_before_any_connection(self, cmd):
		session = AsyncMock()
		client = RelayClient(None, server_id="rly-1", secret="sek", session=session)
		status, body, err = await client._execute_websocket({"type": cmd, "client_name": "x"})
		assert status == 0 and body is None
		assert "credential" in err
		session.ws_connect.assert_not_called()


class TestAudioIntoTheHome:
	"""Speech-to-text takes raw audio and one header; the relay carries JSON
	and its backend forwards only the fields it knows, so the audio arrives
	wrapped in the body, and only for POST /api/stt/."""

	@staticmethod
	def _wrapped(**overrides):
		import base64 as b64
		wrapped = {"base64": b64.b64encode(b"\0\1" * 100).decode(), "content_type": "audio/wav",
		           "headers": {"X-Speech-Content": "format=wav; codec=pcm; sample_rate=16000; "
		                                           "bit_rate=16; channel=1; language=sv"}}
		wrapped.update(overrides)
		return {"$binary": wrapped}

	@pytest.mark.asyncio
	async def test_audio_is_sent_as_bytes_with_the_speech_header(self):
		session, _ = _mock_session_with_response(status=200, text='{"text": "hej", "result": "success"}')
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, body, error = await client.execute("POST", "/api/stt/stt.vome_hearing", self._wrapped())
		assert status == 200 and error is None
		kwargs = session.request.call_args.kwargs
		assert kwargs["data"] == b"\0\1" * 100 and "json" not in kwargs
		assert kwargs["headers"]["Content-Type"] == "audio/wav"
		assert kwargs["headers"]["X-Speech-Content"].startswith("format=wav")
		assert kwargs["headers"]["Authorization"] == "Bearer llt"

	@pytest.mark.parametrize("method,path,body,why", [
		("POST", "/api/services/light/turn_on", None, "except to POST /api/stt/"),
		("GET", "/api/stt/stt.vome_hearing", None, "except to POST /api/stt/"),
		("POST", "/api/stt/stt.x", {"headers": {"Authorization": "Bearer other"}}, "header"),
		("POST", "/api/stt/stt.x", {"headers": {"X-Speech-Content": "a\r\nX-Evil: 1"}}, "header"),
		("POST", "/api/stt/stt.x", {"content_type": "text/html"}, "type"),
		("POST", "/api/stt/stt.x", {"base64": "!!!"}, "base64"),
	])
	@pytest.mark.asyncio
	async def test_nothing_else_may_send_bytes_or_headers(self, method, path, body, why):
		session, _ = _mock_session_with_response(status=200, text="{}")
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		status, _, error = await client.execute(method, path, self._wrapped(**(body or {})))
		assert status == 0 and why in error
		session.request.assert_not_called()

	@pytest.mark.asyncio
	async def test_an_ordinary_json_body_is_untouched(self):
		session, _ = _mock_session_with_response(status=200, text="[]")
		client = _client(session, local_token="llt", local_url="http://127.0.0.1:8123")
		await client.execute("POST", "/api/services/light/turn_on", {"entity_id": "light.hall"})
		kwargs = session.request.call_args.kwargs
		assert kwargs["json"] == {"entity_id": "light.hall"} and "data" not in kwargs
