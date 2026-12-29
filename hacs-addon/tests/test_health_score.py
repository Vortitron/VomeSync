# flake8: noqa
"""The health score, run from inside Home Assistant before there is an account.

The flow being pinned here is the one a stranger walks:

1. Press the button in a Home Assistant that has never heard of Vome.
2. It gets a temporary link, a queued check, and one URL to open.
3. The report comes back and lives here — on a sensor, with the findings.
4. Sign in from that URL to keep it, or Vome deletes the lot in a day.

The two things that would be unforgivable to get wrong are both here: a
temporary link must never be presented as a permanent one (step 4 is a
decision, not a formality), and the report must survive on this side when
Vome deletes its copy.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

import custom_components.vomesync.health_score as hs
import custom_components.vomesync.relay_client as hs_relay
from custom_components.vomesync.const import (
	CONF_BACKUP,
	CONF_BACKUP_SECRET,
	CONF_RELAY,
	CONF_RELAY_FORWARD_UI,
	CONF_RELAY_GUEST,
	CONF_RELAY_GUEST_CLAIM_URL,
	CONF_RELAY_GUEST_EXPIRES,
	CONF_RELAY_REMOTE_URL,
	CONF_RELAY_SECRET,
	CONF_RELAY_SERVER_ID,
	DOMAIN,
	backup_secret_server_id,
)
from custom_components.vomesync.relay_client import (
	async_fetch_health_report,
	async_request_guest_run,
	async_request_remote_address,
	async_start_health_check,
)


HOSTED_BACKUP_KEY = (
	"vbk_3d80386f-279a-4388-accb-5d8dd9d1ac71.RmFrZVRva2VuVmFsdWU"
)


# ── The HTTP calls ──────────────────────────────────────────────────────────

def _session_returning(payload, status=200):
	response = AsyncMock()
	response.status = status
	response.json.return_value = payload
	response.text.return_value = json.dumps(payload)
	response.raise_for_status = MagicMock()
	session = AsyncMock(spec=aiohttp.ClientSession)
	session.post.return_value.__aenter__.return_value = response
	session.request.return_value.__aenter__.return_value = response
	return session


class TestTheCalls:
	@pytest.mark.asyncio
	async def test_a_guest_run_is_one_post(self):
		"""No code to read off one screen and type into another."""
		session = _session_returning({
			"server_id": "rly-1", "relay_secret": "rly_rly-1.s",
			"claim_url": "https://vome.io/score/try?k=tok", "expires_at": 123,
		})
		result = await async_request_guest_run(
			session, "https://vome.io", "My HA", instance_id="uuid-1",
		)
		assert result["claim_url"].startswith("https://vome.io/score/try?k=")
		args, kwargs = session.post.call_args
		assert args[0] == "https://vome.io/api/v1/relay/guest"
		assert kwargs["json"] == {
			"name": "My HA", "use_ai": True, "instance_id": "uuid-1",
		}

	@pytest.mark.asyncio
	async def test_the_report_is_fetched_with_the_relay_secret(self):
		"""The credential this house already holds — so it can only ever
		read its own report."""
		session = _session_returning({"status": "done", "report": {"score": 71}})
		result = await async_fetch_health_report(session, "https://vome.io", "rly_x.y")
		assert result["report"]["score"] == 71
		args, kwargs = session.request.call_args
		assert args[0] == "GET"
		assert args[1] == "https://vome.io/api/sync/agent/health-report"
		assert kwargs["headers"]["Authorization"] == "Bearer rly_x.y"

	@pytest.mark.asyncio
	async def test_not_yet_is_not_an_error(self):
		"""202 (running) and 404 (never run) are answers, not failures —
		raising on them would turn "not yet" into "broken"."""
		session = _session_returning({"status": "queued", "report": None}, status=202)
		result = await async_fetch_health_report(session, "https://vome.io", "rly_x.y")
		assert result["_status"] == 202
		assert result["report"] is None

	@pytest.mark.asyncio
	async def test_a_refused_credential_does_raise(self):
		session = _session_returning({"error": "nope"}, status=401)
		with pytest.raises(RuntimeError):
			await async_fetch_health_report(session, "https://vome.io", "stale")

	@pytest.mark.asyncio
	async def test_a_linked_house_asks_for_a_check_itself(self):
		session = _session_returning({"status": "queued", "report_id": "r1"}, status=202)
		result = await async_start_health_check(session, "https://vome.io", "rly_x.y")
		assert result["status"] == "queued"
		args, _ = session.request.call_args
		assert args[0] == "POST"
		assert args[1] == "https://vome.io/api/sync/agent/health-check"

	@pytest.mark.asyncio
	async def test_a_linked_house_asks_for_a_remote_address_itself(self):
		session = _session_returning({"remote_url": "https://k7m2xq9p.home.vome.io"})
		result = await async_request_remote_address(session, "https://vome.io", "rly_x.y")
		assert result["remote_url"].endswith(".home.vome.io")
		args, kwargs = session.request.call_args
		assert args[0] == "POST"
		assert args[1] == "https://vome.io/api/sync/agent/remote-address"
		assert kwargs["headers"]["Authorization"] == "Bearer rly_x.y"


# ── The flow ────────────────────────────────────────────────────────────────

class _Entry:
	"""A config entry that records what the flow writes back to it."""

	def __init__(self, options=None):
		self.entry_id = "entry-1"
		self.data = {}
		self.options = dict(options or {})


def _hass(entry):
	hass = MagicMock()
	hass.data = {}
	hass.config.location_name = "My House"

	def _update_entry(target, options=None, **_kwargs):
		if options is not None:
			target.options = dict(options)

	hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)
	return hass


@pytest.fixture
def linked_entry():
	return _Entry({CONF_RELAY: {
		CONF_RELAY_SERVER_ID: "rly-9", CONF_RELAY_SECRET: "rly_rly-9.s",
	}})


class TestRunningItFromAnUnlinkedHouse:
	@pytest.mark.asyncio
	async def test_it_links_itself_and_hands_over_one_url(self):
		entry = _Entry()
		hass = _hass(entry)
		opened = {
			"server_id": "rly-1", "relay_secret": "rly_rly-1.s",
			"relay_ws_url": "wss://sync.vome.io/ws/relay",
			"claim_url": "https://vome.io/score/try?k=tok",
			"expires_at": 4_100_000_000, "report_id": "r1",
			"remote_url": "https://k7m2xq9p.home.vome.io",
		}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_request_guest_run", AsyncMock(return_value=opened)), \
				patch.object(hs, "async_start_relay", AsyncMock()) as start_relay, \
				patch.object(hs.persistent_notification, "async_create") as notify:
			result = await hs.async_run_check(hass, entry)

		assert result["guest"] is True
		assert result["claim_url"] == "https://vome.io/score/try?k=tok"
		assert result["remote_url"] == "https://k7m2xq9p.home.vome.io"
		# The tunnel has to come up or the queued check has nothing to read.
		start_relay.assert_awaited_once()
		# The link is the flow, so it is put in front of the person.
		assert "score/try?k=tok" in notify.call_args[0][1]
		assert "k7m2xq9p.home.vome.io" in notify.call_args[0][1]

		relay = entry.options[CONF_RELAY]
		assert relay[CONF_RELAY_SERVER_ID] == "rly-1"
		assert relay[CONF_RELAY_GUEST] is True
		assert relay[CONF_RELAY_GUEST_CLAIM_URL].endswith("k=tok")
		assert relay[CONF_RELAY_REMOTE_URL] == "https://k7m2xq9p.home.vome.io"
		assert relay[CONF_RELAY_FORWARD_UI] is True

	@pytest.mark.asyncio
	async def test_a_guest_run_against_staging_stays_pointed_at_staging(self):
		"""``_open_guest_run`` must record which Vome issued the credentials.

		Before this fix, only the relay dict (server id / secret / ws url)
		was persisted — not which portal granted them. Every later call
		(``_portal_url(entry)``) then fell back to production regardless,
		so a guest run opened against staging would have its own
		"check again" and "refresh the report" calls ask *production*
		about a server id production has never heard of.
		"""
		entry = _Entry({"portal_url": "https://staging.vome.io"})
		hass = _hass(entry)
		opened = {
			"server_id": "rly-8b6e4c3c8283", "relay_secret": "rly_rly-8b6e4c3c8283.s",
			"relay_ws_url": "wss://dev.sync.vome.io/ws/relay",
			"claim_url": "https://staging.vome.io/score/try?k=tok",
			"expires_at": 4_100_000_000, "report_id": "r1",
		}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_request_guest_run", AsyncMock(return_value=opened)) as guest_run, \
				patch.object(hs, "async_start_relay", AsyncMock()), \
				patch.object(hs.persistent_notification, "async_create"):
			await hs.async_run_check(hass, entry)

		# Opened against the site this entry already pointed at, not the default.
		assert guest_run.call_args[0][1] == "https://staging.vome.io"
		# And that site is still what a later call would use — it must not
		# have been dropped when the relay credentials were saved.
		assert entry.options["portal_url"] == "https://staging.vome.io"
		assert hs._portal_url(entry) == "https://staging.vome.io"

	@pytest.mark.asyncio
	async def test_a_linked_house_does_not_open_a_second_link(self, linked_entry):
		hass = _hass(linked_entry)
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_request_guest_run", AsyncMock()) as guest, \
				patch.object(hs, "async_start_health_check",
				             AsyncMock(return_value={"status": "queued"})) as check:
			result = await hs.async_run_check(hass, linked_entry)
		guest.assert_not_awaited()
		check.assert_awaited_once()
		assert result["guest"] is False

	@pytest.mark.asyncio
	async def test_a_hosted_vm_runs_the_check_on_its_own_server(self):
		"""No relay on a hosted box — the backup key is the credential."""
		entry = _Entry({CONF_BACKUP: {CONF_BACKUP_SECRET: HOSTED_BACKUP_KEY}})
		hass = _hass(entry)
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_request_guest_run", AsyncMock()) as guest, \
				patch.object(hs, "async_start_health_check",
				             AsyncMock(return_value={"status": "queued"})) as check:
			result = await hs.async_run_check(hass, entry)
		guest.assert_not_awaited()
		check.assert_awaited_once()
		assert check.await_args.args[2] == HOSTED_BACKUP_KEY
		assert result["guest"] is False
		assert result["server_id"] == backup_secret_server_id(HOSTED_BACKUP_KEY)


class TestTheReportComesHome:
	@pytest.mark.asyncio
	async def test_a_finished_report_is_stored_for_the_sensor(self, linked_entry):
		hass = _hass(linked_entry)
		payload = {"status": "done", "guest": False, "report": {
			"score": 84, "summary": "Mostly well.",
			"findings": [{"title": "Backups are stale", "severity": "medium"}],
		}}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report", AsyncMock(return_value=payload)), \
				patch.object(hs, "async_dispatcher_send") as dispatched:
			report = await hs.async_refresh_report(hass, linked_entry)

		assert report["score"] == 84
		assert hs.stored_report(hass, linked_entry.entry_id)["score"] == 84
		# The sensor repaints without polling.
		dispatched.assert_called_once()

	@pytest.mark.asyncio
	async def test_a_running_check_stores_nothing_yet(self, linked_entry):
		hass = _hass(linked_entry)
		payload = {"status": "queued", "guest": False, "report": None}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report", AsyncMock(return_value=payload)):
			assert await hs.async_refresh_report(hass, linked_entry) is None
		assert hs.stored_report(hass, linked_entry.entry_id) is None

	@pytest.mark.asyncio
	async def test_an_unlinked_house_has_nothing_to_ask(self):
		entry = _Entry()
		assert await hs.async_refresh_report(_hass(entry), entry) is None


class TestTheClockIsHonest:
	"""A temporary link must never read as a permanent one."""

	def _guest_entry(self, expires=4_100_000_000):
		return _Entry({CONF_RELAY: {
			CONF_RELAY_SERVER_ID: "rly-1", CONF_RELAY_SECRET: "rly_rly-1.s",
			CONF_RELAY_GUEST: True, CONF_RELAY_GUEST_EXPIRES: expires,
			CONF_RELAY_GUEST_CLAIM_URL: "https://vome.io/score/try?k=tok",
			CONF_RELAY_REMOTE_URL: "https://k7m2xq9p.home.vome.io",
			CONF_RELAY_FORWARD_UI: True,
		}})

	def test_a_day_long_clock_reads_as_a_day(self):
		entry = self._guest_entry()
		assert hs.clock_phrase(entry, now=4_100_000_000 - 86_400) == "a day"

	def test_a_guest_link_says_it_is_one(self):
		entry = self._guest_entry()
		assert hs.is_linked(entry) is True
		assert hs.is_guest(entry) is True
		assert hs.claim_url(entry).endswith("k=tok")
		assert hs.guest_seconds_left(entry, now=4_100_000_000 - 600) == 600

	def test_an_expired_clock_reads_zero_not_negative(self):
		entry = self._guest_entry(expires=1_000)
		assert hs.guest_seconds_left(entry, now=9_000) == 0

	@pytest.mark.asyncio
	async def test_being_claimed_takes_the_clock_off_the_same_link(self):
		"""Signing in re-points the server at the real account — the
		credentials keep working, so nothing needs re-linking here."""
		entry = self._guest_entry()
		hass = _hass(entry)
		payload = {"status": "done", "guest": False, "report": {"score": 90}}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report", AsyncMock(return_value=payload)), \
				patch.object(hs.persistent_notification, "async_dismiss") as dismiss:
			await hs.async_refresh_report(hass, entry)

		relay = entry.options[CONF_RELAY]
		assert CONF_RELAY_GUEST not in relay
		assert CONF_RELAY_GUEST_CLAIM_URL not in relay
		# The same secret and server survive: no reconnection, no re-link.
		assert relay[CONF_RELAY_SECRET] == "rly_rly-1.s"
		assert relay[CONF_RELAY_REMOTE_URL] == "https://k7m2xq9p.home.vome.io"
		assert relay[CONF_RELAY_FORWARD_UI] is True
		dismiss.assert_called_once()

	@pytest.mark.asyncio
	async def test_a_deleted_run_takes_its_credentials_with_it(self):
		"""Vome swept the run. The link is dead, so it must not sit here
		looking alive — and the person is told once, plainly."""
		entry = self._guest_entry()
		hass = _hass(entry)
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report",
				             AsyncMock(side_effect=RuntimeError("HTTP 401"))), \
				patch.object(hs, "async_start_relay", AsyncMock()) as start_relay, \
				patch.object(hs.persistent_notification, "async_create") as notify:
			assert await hs.async_refresh_report(hass, entry) is None

		relay = entry.options[CONF_RELAY]
		assert CONF_RELAY_SECRET not in relay
		assert CONF_RELAY_GUEST not in relay
		assert CONF_RELAY_REMOTE_URL not in relay
		start_relay.assert_awaited_once()  # stops the tunnel
		assert "not saved" in notify.call_args[0][1]

	@pytest.mark.asyncio
	async def test_a_real_link_failing_is_raised_not_swallowed(self, linked_entry):
		"""Only a guest link resolves itself on failure. An account's link
		going bad is a fault to surface, not a link to quietly discard."""
		hass = _hass(linked_entry)
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report",
				             AsyncMock(side_effect=RuntimeError("HTTP 500"))):
			with pytest.raises(RuntimeError):
				await hs.async_refresh_report(hass, linked_entry)
		assert linked_entry.options[CONF_RELAY][CONF_RELAY_SECRET] == "rly_rly-9.s"


# ── The entity ──────────────────────────────────────────────────────────────

class TestTheSensorInTheHouse:
	"""The report has to be readable here, or "we delete ours" costs the
	person their report."""

	def _sensor(self, entry, report=None):
		from custom_components.vomesync.sensor import VomeHealthScoreSensor

		hass = _hass(entry)
		if report is not None:
			hass.data = {DOMAIN: {hs.DATA_HEALTH: {entry.entry_id: report}}}
		sensor = VomeHealthScoreSensor(hass, entry)
		return sensor

	def test_no_check_yet_is_unavailable_not_zero(self, linked_entry):
		"""A health score of nothing is not a health score of 0."""
		sensor = self._sensor(linked_entry)
		assert sensor.available is False
		assert sensor.native_value is None

	def test_the_findings_are_on_the_entity(self, linked_entry):
		sensor = self._sensor(linked_entry, {
			"score": 77, "summary": "Mostly well.",
			"findings": [{"title": "Backups are stale", "severity": "medium"}],
			"categories": [{"category": "hygiene"}],
			"generated_at": 1_780_000_000,
		})
		assert sensor.available is True
		assert sensor.native_value == 77
		attributes = sensor.extra_state_attributes
		assert attributes["findings"][0]["title"] == "Backups are stale"
		assert attributes["summary"] == "Mostly well."
		assert attributes["saved_to_account"] is True
		assert attributes["health_url"].endswith("/servers/rly-9/health")
		assert attributes["online_url"] == attributes["health_url"]
		assert attributes["card_url"].endswith("#score-card")

	def test_a_guest_score_says_it_is_not_saved(self):
		"""Whoever reads this entity — a card, an automation, a person —
		gets told the number is on a clock."""
		entry = _Entry({CONF_RELAY: {
			CONF_RELAY_SERVER_ID: "rly-1", CONF_RELAY_SECRET: "s",
			CONF_RELAY_GUEST: True, CONF_RELAY_GUEST_EXPIRES: 4_100_000_000,
			CONF_RELAY_GUEST_CLAIM_URL: "https://vome.io/score/try?k=tok",
		}})
		attributes = self._sensor(entry, {"score": 61}).extra_state_attributes
		assert attributes["saved_to_account"] is False
		assert attributes["keep_it_url"].endswith("k=tok")
		assert attributes["deleted_in_seconds"] > 0
		assert attributes["online_url"].endswith("k=tok")
		assert "health_url" not in attributes


class TestPanelLinks:
	def test_a_linked_house_points_at_its_health_page(self, linked_entry):
		links = hs.panel_links(linked_entry, {"score": 71})
		assert links["server_id"] == "rly-9"
		assert links["health_url"].endswith("/servers/rly-9/health")
		assert links["online_url"] == links["health_url"]
		assert links["card_url"].endswith("#score-card")

	def test_a_hosted_vm_points_at_its_health_page(self):
		entry = _Entry({CONF_BACKUP: {CONF_BACKUP_SECRET: HOSTED_BACKUP_KEY}})
		links = hs.panel_links(entry, {"score": 71})
		server_id = backup_secret_server_id(HOSTED_BACKUP_KEY)
		assert links["server_id"] == server_id
		assert links["health_url"].endswith(f"/servers/{server_id}/health")
		assert links["online_url"] == links["health_url"]
		assert links["card_url"].endswith("#score-card")

	def test_a_guest_run_points_at_the_claim_url_not_the_owner_page(self):
		entry = _Entry({CONF_RELAY: {
			CONF_RELAY_SERVER_ID: "rly-1", CONF_RELAY_SECRET: "s",
			CONF_RELAY_GUEST: True,
			CONF_RELAY_GUEST_CLAIM_URL: "https://vome.io/score/try?k=tok",
		}})
		links = hs.panel_links(entry, {"score": 61})
		assert links["online_url"].endswith("k=tok")
		assert links["health_url"] == ""
		assert links["card_url"].endswith("k=tok")
		assert links["remote_url"] == ""


class TestSayingWhichHouseThisIs:
	"""Vome tells a re-link from a new house by the instance's own uuid.

	Without it, unlinking and linking again arrived as a stranger and left
	the previous server holding every health report — which is how it was
	found, on a real instance.
	"""

	@pytest.mark.asyncio
	async def test_it_reads_the_instance_id(self):
		hass = MagicMock()
		hass.data = {"core.uuid": "from-storage"}
		with patch.dict("sys.modules"):
			got = await hs_relay.async_instance_id(hass)
		assert got

	@pytest.mark.asyncio
	async def test_an_install_that_will_not_say_still_links(self):
		"""No uuid is the old behaviour, not a failure to link."""
		hass = MagicMock()
		hass.data = {}
		with patch("homeassistant.helpers.instance_id.async_get",
		           side_effect=RuntimeError("no storage")):
			assert await hs_relay.async_instance_id(hass) == ""

	@pytest.mark.asyncio
	async def test_the_guest_run_sends_it_too(self):
		"""So claiming can find the account's own row for this house."""
		entry = _Entry()
		hass = _hass(entry)
		opened = {
			"server_id": "rly-1", "relay_secret": "s", "claim_url": "u",
			"expires_at": 1, "report_id": "r1",
		}
		sent = {}

		async def _guest(session, portal_url, name=None, use_ai=True, instance_id=None):
			sent["instance_id"] = instance_id
			return opened

		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_instance_id", AsyncMock(return_value="uuid-9")), \
				patch.object(hs, "async_request_guest_run", _guest), \
				patch.object(hs, "async_start_relay", AsyncMock()), \
				patch.object(hs.persistent_notification, "async_create"):
			await hs.async_run_check(hass, entry)
		assert sent["instance_id"] == "uuid-9"


class TestTheReportSurvivesARestart:
	"""Home Assistant forgets the report on restart; Vome does not.

	GamlaBio, 20 Oct 2026: the sensor sat on "unavailable" for three days
	after a restart and the MCP said the home had no score, while Vome
	held a finished report the whole time.
	"""

	@pytest.mark.asyncio
	async def test_a_linked_house_asks_for_its_last_report_at_start_up(self, linked_entry):
		hass = _hass(linked_entry)
		payload = {"status": "done", "guest": False, "report": {"score": 71, "findings": []}}
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report", AsyncMock(return_value=payload)), \
				patch.object(hs, "async_dispatcher_send"):
			report = await hs.async_restore_report(hass, linked_entry)
		assert report["score"] == 71
		assert hs.stored_report(hass, linked_entry.entry_id)["score"] == 71

	@pytest.mark.asyncio
	async def test_an_unlinked_house_asks_nothing(self):
		entry = _Entry()
		with patch.object(hs, "async_fetch_health_report", AsyncMock()) as fetch:
			assert await hs.async_restore_report(_hass(entry), entry) is None
		fetch.assert_not_awaited()

	@pytest.mark.asyncio
	async def test_a_vome_that_is_down_costs_the_entry_nothing(self, linked_entry):
		hass = _hass(linked_entry)
		with patch.object(hs, "async_get_clientsession", return_value=MagicMock()), \
				patch.object(hs, "async_fetch_health_report",
				             AsyncMock(side_effect=RuntimeError("502 from Vome"))):
			assert await hs.async_restore_report(hass, linked_entry) is None
		assert hs.stored_report(hass, linked_entry.entry_id) is None

	def test_set_up_schedules_it_off_the_setup_path(self):
		"""The call sits in async_setup_entry as a background task, after the
		platforms exist to receive the signal."""
		import inspect
		import custom_components.vomesync as init_module
		source = inspect.getsource(init_module.async_setup_entry)
		platforms = source.index("async_forward_entry_setups(entry, loaded)")
		restore = source.index("health_score.async_restore_report(hass, entry)")
		assert platforms < restore
		assert "async_create_background_task" in source[platforms:restore + 80]


# ── Waiting for the check that was asked for ────────────────────────────────

class TestTheRightReportIsWaitedFor:
	"""29 Dec 2026: the sensor kept a twelve-day-old score. The first poll came
	fifteen seconds in, got the report before, and the wait ended there."""

	async def _watch(self, entry, answers, report_id="new"):
		hass = _hass(entry)
		replies = AsyncMock(side_effect=answers)
		with patch.object(hs, "async_refresh_report", replies), \
			patch.object(hs, "_notify_result", AsyncMock()) as told, \
			patch("asyncio.sleep", AsyncMock()):
			got = await hs.async_watch_for_report(hass, entry, report_id=report_id)
		return got, told, replies

	@pytest.mark.asyncio
	async def test_the_report_before_is_not_taken_for_it(self, linked_entry):
		old, new = {"id": "old", "score": 34}, {"id": "new", "score": 28}
		got, told, replies = await self._watch(linked_entry, [old, None, old, new])
		assert got == new
		assert replies.await_count == 4
		told.assert_awaited_once()

	@pytest.mark.asyncio
	async def test_a_check_that_failed_ends_the_wait_quietly(self, linked_entry):
		old = {"id": "old", "score": 34, "newest": {"id": "new", "status": "failed"}}
		got, told, replies = await self._watch(linked_entry, [old])
		assert got is None
		assert replies.await_count == 1
		told.assert_not_awaited()

	@pytest.mark.asyncio
	async def test_a_first_check_with_no_id_takes_what_comes(self, linked_entry):
		got, _told, _replies = await self._watch(linked_entry, [None, {"id": "x"}], report_id="")
		assert got == {"id": "x"}


def test_the_findings_are_not_written_to_the_recorder():
	from custom_components.vomesync.sensor import VomeHealthScoreSensor
	assert {"findings", "categories"} <= VomeHealthScoreSensor._unrecorded_attributes
