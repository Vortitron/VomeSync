"""The Home Assistant health score, run and read from inside the house.

Vome's health check reads an instance and writes up what it finds: noisy
sensors, a swelling database, dead entities, backups that stopped
happening.  Until now you had to go to vome.io, sign up, link this Home
Assistant and *then* find out.  The order was backwards, and every step
was a reason to stop.

So the button is here instead, and it works before there is an account:

* **Not linked** — :func:`async_run_check` asks Vome for a guest run
  (``POST /api/v1/relay/guest``).  That returns relay credentials, a
  random web address, and a ``claim_url``, so the tunnel comes up, the
  check runs, and the owner gets one link to open.  The whole thing
  deletes itself at Vome's end in a day unless they sign in from that
  link.
* **Linked** — the same button just asks for a check on the account
  that already owns this instance.

Either way the finished report is pulled back here
(``GET /api/sync/agent/health-report``) and published as a sensor with
the findings on it, because a report about *this* system belongs on it.
That is also what makes the guest deal fair: when Vome deletes its copy,
the house still has one.

The guest link is deliberately marked as such in options
(``CONF_RELAY_GUEST``).  It is a real relay link — same shape, same
client — but it is on a clock, and this integration must never present a
temporary link as a finished one.  When Vome reports the run has been
claimed, the flag comes off and it becomes an ordinary link with no
reconnection needed.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.components import persistent_notification
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
	CONF_RELAY,
	CONF_RELAY_FORWARD_UI,
	CONF_RELAY_GUEST,
	CONF_RELAY_GUEST_CLAIM_URL,
	CONF_RELAY_GUEST_EXPIRES,
	CONF_RELAY_REMOTE_URL,
	CONF_RELAY_SECRET,
	CONF_RELAY_SERVER_ID,
	CONF_RELAY_WS_URL,
	DEFAULT_PORTAL_URL,
	DOMAIN,
	relay_ws_url_for_portal,
)
from .relay_client import (
	async_fetch_health_report,
	async_instance_id,
	async_request_guest_run,
	async_start_health_check,
	async_start_relay,
)

_LOGGER = logging.getLogger(__name__)

# hass.data[DOMAIN][DATA_HEALTH][entry_id] -> the last report we were given.
DATA_HEALTH = "health_score"

# Told to the sensor when a report lands, so it repaints without polling.
SIGNAL_HEALTH_UPDATED = f"{DOMAIN}_health_score_updated"

NOTIFICATION_ID = f"{DOMAIN}_health_score"

# How long to wait for a queued check before giving up on watching it.  The
# check itself takes a minute or two; this is the ceiling, not the target.
POLL_INTERVAL_SECONDS = 15
# Checks wait their turn at Vome behind longer jobs (a big home's backup), so
# after ten minutes keep looking, only less often.
POLL_TIMEOUT_SECONDS = 45 * 60
POLL_EAGER_SECONDS = 600
POLL_PATIENT_INTERVAL_SECONDS = 60


def _relay(entry: ConfigEntry) -> dict:
	relay = (entry.options or {}).get(CONF_RELAY)
	return dict(relay) if isinstance(relay, dict) else {}


def _portal_url(entry: ConfigEntry) -> str:
	data = {**(entry.data or {}), **(entry.options or {})}
	return str(data.get("portal_url") or DEFAULT_PORTAL_URL).rstrip("/")


def _agent_credentials(entry: ConfigEntry) -> tuple:
	"""``(server_id, secret)`` the health endpoints will accept.

	A linked home holds a relay secret. A VomeHome-hosted VM has no
	relay — a tunnel to itself is nonsense — and holds a backup key
	instead. The portal's agent endpoints accept both. Falling through
	to a throwaway guest run when the backup key is already there is
	what hid the health page, the AI Doctor and the shareable card
	from paying hosting customers.
	"""
	from .backup_client import credentials_for_entry

	server_id, secret = credentials_for_entry(entry)
	return str(server_id or ""), str(secret or "")


def is_linked(entry: ConfigEntry) -> bool:
	"""Whether this entry can talk to Vome as an existing house.

	Guest runs count: they hold real relay credentials, just on a clock.
	A backup key on a hosted VM also counts — that house already has an
	account.
	"""
	server_id, secret = _agent_credentials(entry)
	return bool(server_id and secret)


def is_guest(entry: ConfigEntry) -> bool:
	"""Whether the only link we have is a temporary, login-free one."""
	return bool(_relay(entry).get(CONF_RELAY_GUEST))


def guest_seconds_left(entry: ConfigEntry, *, now: Optional[float] = None) -> int:
	expires = _relay(entry).get(CONF_RELAY_GUEST_EXPIRES)
	if not expires:
		return 0
	now = time.time() if now is None else now
	return max(0, int(expires) - int(now))


def claim_url(entry: ConfigEntry) -> str:
	return str(_relay(entry).get(CONF_RELAY_GUEST_CLAIM_URL) or "")


def remote_url(entry: ConfigEntry) -> str:
	return str(_relay(entry).get(CONF_RELAY_REMOTE_URL) or "")


def clock_phrase(entry: ConfigEntry, *, now: Optional[float] = None) -> str:
	"""How long this guest run has left, in words a person can use.

	A day-long TTL should read as "a day", not "1440 minutes".  Tests
	use a far-future expiry; that still lands on "a day".
	"""
	secs = guest_seconds_left(entry, now=now)
	if secs >= 20 * 3600:
		return "a day"
	if secs >= 90 * 60:
		hours = max(1, round(secs / 3600))
		return "an hour" if hours == 1 else f"{hours} hours"
	mins = max(1, secs // 60)
	return f"{mins} minutes"


def panel_links(entry: ConfigEntry, report: Optional[dict] = None) -> dict:
	"""URLs the add-on panel, the sensor and the notification can show.

	Built from this house's own credentials so the panel does not have
	to wait for a stale status payload before it can link anywhere.
	A guest run's live page is the claim URL; the signed-in health
	page would 302 to login.
	"""
	portal = _portal_url(entry)
	server_id, _secret = _agent_credentials(entry)
	guest = is_guest(entry)
	claim = claim_url(entry)
	health = f"{portal}/servers/{server_id}/health" if server_id else ""
	share = ""
	if isinstance(report, dict):
		share = str(report.get("share_url") or "")
		token = str(report.get("share_token") or "")
		if token and not share:
			share = f"{portal}/score/{token}"
	card = f"{health}#score-card" if health else f"{portal}/score"
	if guest:
		online = claim or share
		health_out = ""
		card_out = claim or f"{portal}/score"
	else:
		online = share or health
		health_out = health
		card_out = card if health else f"{portal}/score"
	return {
		"portal_url": portal,
		"server_id": server_id,
		"health_url": health_out,
		"share_url": share,
		"card_url": card_out,
		"online_url": online,
		"keep_it_url": claim,
		"remote_url": remote_url(entry),
	}


def stored_report(hass: HomeAssistant, entry_id: str) -> Optional[dict]:
	"""The last report we pulled back, or None."""
	return (hass.data.get(DOMAIN, {}).get(DATA_HEALTH) or {}).get(entry_id)


@callback
def _store_report(hass: HomeAssistant, entry_id: str, report: Optional[dict]) -> None:
	bucket = hass.data.setdefault(DOMAIN, {}).setdefault(DATA_HEALTH, {})
	if report is None:
		bucket.pop(entry_id, None)
	else:
		bucket[entry_id] = report
	async_dispatcher_send(hass, SIGNAL_HEALTH_UPDATED, entry_id)


async def _save_relay(
	hass: HomeAssistant, entry: ConfigEntry, relay: dict, *, portal_url: Optional[str] = None,
) -> None:
	options = dict(entry.options or {})
	options[CONF_RELAY] = relay
	if portal_url:
		# The credentials in ``relay`` only work against the Vome that just
		# issued them. Without recording it here, _portal_url() falls back
		# to the default (production) for every later call regardless of
		# which site actually granted this link — e.g. a guest run opened
		# against staging would have every subsequent health check silently
		# asking production about a server id it has never heard of.
		options["portal_url"] = portal_url
	hass.config_entries.async_update_entry(entry, options=options)


async def _open_guest_run(hass: HomeAssistant, entry: ConfigEntry, use_ai: bool) -> dict:
	"""Get a temporary link and a queued check from Vome, and connect it."""
	session = async_get_clientsession(hass)
	portal_url = _portal_url(entry)
	opened = await async_request_guest_run(
		session, portal_url, name=hass.config.location_name or "", use_ai=use_ai,
		# Recorded now so that claiming this run later can find the
		# account's own row for this house rather than adding another.
		instance_id=await async_instance_id(hass),
	)
	relay = _relay(entry)
	relay.update({
		CONF_RELAY_SERVER_ID: opened.get("server_id"),
		CONF_RELAY_SECRET: opened.get("relay_secret"),
		CONF_RELAY_WS_URL: relay_ws_url_for_portal(
			portal_url, opened.get("relay_ws_url"),
		),
		CONF_RELAY_GUEST: True,
		CONF_RELAY_GUEST_EXPIRES: opened.get("expires_at"),
		CONF_RELAY_GUEST_CLAIM_URL: opened.get("claim_url"),
		# The companion app talks HTTP to Core.  Without this the hostname
		# Vome just published is a 502.
		CONF_RELAY_FORWARD_UI: True,
	})
	url = str(opened.get("remote_url") or "")
	if url:
		relay[CONF_RELAY_REMOTE_URL] = url
	await _save_relay(hass, entry, relay, portal_url=portal_url)
	# The check Vome queued needs the tunnel up to read anything.
	await async_start_relay(hass, entry)
	_LOGGER.info(
		"Vome health score: guest run opened (server %s), expires at %s",
		opened.get("server_id"), opened.get("expires_at"),
	)
	return opened


async def async_run_check(
	hass: HomeAssistant, entry: ConfigEntry, *, use_ai: bool = True,
) -> dict:
	"""Start a health check, linking this Home Assistant first if needed.

	Returns ``{'status', 'guest', 'claim_url', 'expires_at'}``.  Raises on
	a failure worth showing: the caller is a service the user pressed, so
	silence would be the wrong answer.
	"""
	if not is_linked(entry):
		opened = await _open_guest_run(hass, entry, use_ai)
		await _notify_guest_run(hass, entry, opened)
		return {
			"status": "queued",
			"guest": True,
			"claim_url": opened.get("claim_url"),
			"expires_at": opened.get("expires_at"),
			"server_id": opened.get("server_id") or "",
			"remote_url": opened.get("remote_url") or remote_url(entry),
		}

	session = async_get_clientsession(hass)
	server_id, secret = _agent_credentials(entry)
	result = await async_start_health_check(
		session, _portal_url(entry), secret, use_ai=use_ai,
	)
	return {
		"status": result.get("status") or "queued",
		"guest": is_guest(entry),
		"claim_url": claim_url(entry),
		"expires_at": _relay(entry).get(CONF_RELAY_GUEST_EXPIRES),
		"server_id": server_id,
		"remote_url": remote_url(entry),
		"report_id": result.get("report_id") or "",
	}


async def async_refresh_report(
	hass: HomeAssistant, entry: ConfigEntry,
) -> Optional[dict]:
	"""Pull the latest finished report back into this Home Assistant.

	Returns the report, or None while one is still running.  A guest link
	that Vome has since deleted resolves itself here rather than being
	left to rot: the credentials stop working, so the flag and the link
	come off and the user is told once.
	"""
	if not is_linked(entry):
		return None
	session = async_get_clientsession(hass)
	_server_id, secret = _agent_credentials(entry)
	try:
		payload = await async_fetch_health_report(
			session, _portal_url(entry), secret,
		)
	except RuntimeError as err:
		if is_guest(entry):
			await _forget_expired_guest(hass, entry)
			_LOGGER.info("Vome health score: the guest run has ended (%s)", err)
			return None
		raise

	# Vome tells us whether this house is still on a throwaway run, so the
	# "keep it" nagging stops the moment they have.
	if is_guest(entry) and payload.get("guest") is False:
		await _guest_was_claimed(hass, entry)

	report = payload.get("report")
	if not report:
		return None
	newest = payload.get("newest")
	if isinstance(report, dict) and isinstance(newest, dict):
		report["newest"] = newest
	# URLs live next to the findings so the panel can link without
	# reconstructing them from a stale status payload.
	if isinstance(report, dict):
		for key in ("health_url", "share_url", "card_url", "online_url"):
			if payload.get(key):
				report[key] = payload[key]
		if payload.get("card_included") is not None:
			report["card_included"] = bool(payload.get("card_included"))
	_store_report(hass, entry.entry_id, report)
	return report


async def async_restore_report(hass: HomeAssistant, entry: ConfigEntry) -> Optional[dict]:
	"""Bring the last finished report back after a restart.

	The report lives in ``hass.data`` for the sensor's sake, so every
	restart of Home Assistant emptied it: the health score sensor sat on
	"unavailable" until somebody pressed the button again, and anything
	reading the sensor (the MCP's vome_health_report, a dashboard card)
	said the home had no score. GamlaBio, 20 Oct 2026: three days of a
	score it had paid for showing as nothing.

	Vome keeps the report, so the fix is to ask for it once at start-up.
	Best effort and quiet: an unlinked home has nothing to ask for, and a
	Vome that is down must not fail the entry or wake anyone.
	"""
	if not is_linked(entry):
		return None
	try:
		return await async_refresh_report(hass, entry)
	except Exception as err:  # noqa: BLE001 - never the entry's problem
		_LOGGER.debug("Vome health score: could not restore the last report: %s", err)
		return None


async def async_watch_for_report(
	hass: HomeAssistant, entry: ConfigEntry, *, timeout: int = POLL_TIMEOUT_SECONDS,
	report_id: str = "",
) -> Optional[dict]:
	"""Poll until the queued check finishes, then publish it.

	``report_id`` is the check being waited for. The first answer used to be
	taken for it, and that is the report *before* it whenever the new one is
	still running, so the sensor kept the old score and nobody was told.

	Deliberately a bounded loop rather than a permanent timer: a check is
	something a person just asked for, and nothing here should keep
	talking to Vome after they have stopped waiting for it.
	"""
	import asyncio

	started = time.monotonic()
	deadline = started + timeout
	while time.monotonic() < deadline:
		eager = time.monotonic() - started < POLL_EAGER_SECONDS
		await asyncio.sleep(POLL_INTERVAL_SECONDS if eager else POLL_PATIENT_INTERVAL_SECONDS)
		try:
			report = await async_refresh_report(hass, entry)
		except Exception as err:  # noqa: BLE001 - a poll failure is not fatal
			_LOGGER.debug("Vome health score: poll failed (%s)", err)
			continue
		if report and report_id and report.get("id") != report_id:
			newest = report.get("newest") or {}
			if newest.get("id") == report_id and newest.get("status") == "failed":
				_LOGGER.warning("Vome health score: the check did not finish; the last score stands")
				return None
			continue
		if report:
			await _notify_result(hass, entry, report)
			return report
	_LOGGER.info("Vome health score: gave up waiting for the check to finish")
	return None


# ── Telling the person what happened ────────────────────────────────────────

async def _notify_guest_run(hass: HomeAssistant, entry: ConfigEntry, opened: dict) -> None:
	"""One notification: the address if we have one, and the keep-it link."""
	url = str(opened.get("remote_url") or remote_url(entry) or "")
	claim = str(opened.get("claim_url") or "")
	if not url and not claim:
		return
	clock = clock_phrase(entry)
	lines = []
	if url:
		lines.append(
			f"Your Home Assistant is reachable at:\n\n{url}\n\n"
			"Point the Home Assistant app at it. Sign in to Home Assistant as "
			"you usually would — no router ports, no domain to buy."
		)
	if claim:
		lead = (
			"A health check is running. Open it online here:"
			if url else
			"Your health check is running. Open it online here:"
		)
		lines.append(f"{lead}\n\n{claim}")
	lines.append(
		f"This is not tied to an account yet — Vome deletes the address, the "
		f"check, and the link to this Home Assistant in {clock} unless you "
		"sign in from that page and keep it. The report stays here either way."
	)
	persistent_notification.async_create(
		hass,
		"\n\n".join(lines),
		title="Vome health score",
		notification_id=NOTIFICATION_ID,
	)


async def _notify_result(hass: HomeAssistant, entry: ConfigEntry, report: dict) -> None:
	score = report.get("score")
	lines = [f"Health score: {score}/100." if score is not None else "Check finished."]
	if report.get("summary"):
		lines.append(str(report["summary"]))
	links = panel_links(entry, report)
	if is_guest(entry) and links.get("keep_it_url"):
		lines.append(
			f"This run is not saved to an account. Keep it (and this link to "
			f"Home Assistant) by signing in at {links['keep_it_url']} — "
			f"{clock_phrase(entry)} left."
		)
	elif links.get("online_url"):
		lines.append(f"Open this score online: {links['online_url']}")
		if links.get("card_url") and links["card_url"] != links.get("online_url"):
			lines.append(
				"Ask the AI Doctor there, or publish a shareable card "
				f"({links['card_url']}). Hosting and Connect customers publish free."
			)
		elif links.get("card_url"):
			lines.append(
				"Ask the AI Doctor on that page, or publish a shareable card. "
				"Hosting and Connect customers publish free."
			)
	persistent_notification.async_create(
		hass, "\n\n".join(lines), title="Vome health score",
		notification_id=NOTIFICATION_ID,
	)


async def _guest_was_claimed(hass: HomeAssistant, entry: ConfigEntry) -> None:
	"""The run is on a real account now: same link, no clock."""
	relay = _relay(entry)
	for key in (CONF_RELAY_GUEST, CONF_RELAY_GUEST_EXPIRES, CONF_RELAY_GUEST_CLAIM_URL):
		relay.pop(key, None)
	await _save_relay(hass, entry, relay)
	persistent_notification.async_dismiss(hass, NOTIFICATION_ID)
	_LOGGER.info("Vome health score: this Home Assistant is now linked to an account")


async def _forget_expired_guest(hass: HomeAssistant, entry: ConfigEntry) -> None:
	"""Drop a temporary link Vome has deleted, and say so once."""
	relay = _relay(entry)
	for key in (
		CONF_RELAY_SERVER_ID, CONF_RELAY_SECRET, CONF_RELAY_WS_URL,
		CONF_RELAY_GUEST, CONF_RELAY_GUEST_EXPIRES, CONF_RELAY_GUEST_CLAIM_URL,
		CONF_RELAY_REMOTE_URL, CONF_RELAY_FORWARD_UI,
	):
		relay.pop(key, None)
	await _save_relay(hass, entry, relay)
	await async_start_relay(hass, entry)  # no credentials now: stops the tunnel
	persistent_notification.async_create(
		hass,
		(
			"Your Vome health check was not saved, so the temporary link to this "
			"Home Assistant has ended and Vome has deleted its copy. The last "
			"report is still here. Run another check any time — and sign in "
			"during that one to keep it."
		),
		title="Vome health score",
		notification_id=NOTIFICATION_ID,
	)
