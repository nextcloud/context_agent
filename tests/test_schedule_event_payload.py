# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Payload-level tests for schedule_event serialization.

Run standalone (needs the AppAPI env, e.g. `set -a; source test.env; set +a`):

	PYTHONPATH=. .venv/bin/python tests/test_schedule_event_payload.py

or via pytest when available. The network layer is stubbed: NextcloudApp inside
the calendar tools is replaced with a fake, and the ICS payload handed to CalDAV
add_event is captured. This is the layer the all-day regression (PR 257 review)
lived at — a dav roundtrip only proves an event got created, not its shape.
"""
import asyncio
import inspect
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
	import pytest
except ImportError:  # standalone mode, see __main__ block
	pytest = None

import niquests  # noqa: E402
import recurring_ical_events  # noqa: E402
from icalendar import Calendar as ICalendar  # noqa: E402

from ex_app.lib.all_tools import calendar as cal  # noqa: E402
from ex_app.lib import nc_clients  # noqa: E402

CAPTURED = {}


class _FakeCalendar:
	name = "Personal"

	def add_event(self, ics):
		CAPTURED["ics"] = ics


class _FakePrincipal:
	def calendars(self):
		return [_FakeCalendar()]


class _FakeCal:
	def principal(self):
		return _FakePrincipal()


class _FakeNc:
	cal = _CalNS = None  # placeholder replaced below


class _FakeNcImpl:
	cal = None

	def set_user(self, user):
		pass

	@property
	def user(self):
		async def _u():
			return "payload-test"

		return _u()

	def ocs(self, method, path):
		return {
			"email": "payload-test@example.com",
			"displayname": "Payload Test",
			"timezone": "Europe/Berlin",
		}


_FakeNcImpl.cal = _FakeCal()


def _schedule_event_sync():
	nc_clients.NextcloudApp = lambda: _FakeNcImpl()
	tools = asyncio.run(cal.get_tools(_FakeNcImpl()))
	by_name = {t.name: t for t in tools}
	wrapper = getattr(by_name["schedule_event"], "coroutine", None) or by_name["schedule_event"].func
	return inspect.getclosurevars(wrapper).nonlocals["schedule_event_sync"]


def _schedule(**kwargs):
	CAPTURED.clear()
	args = {
		"calendar_name": "Personal",
		"title": "Payload test",
		"description": "n/a",
		"start_date": "2026-10-17",
		"end_date": "2026-10-17",
		"attendees": None,
		"start_time": None,
		"end_time": None,
		"location": None,
		"timezone": "Europe/Berlin",
	}
	args.update(kwargs)
	CAPTURED["result"] = _schedule_event_sync()(**args)
	return CAPTURED["ics"]


def _unfold(ics):
	"""icalendar line-folds long values; join continuation lines before asserting."""
	lines = ics.splitlines()
	out = []
	for line in lines:
		if line[:1] in (" ", "\t") and out:
			out[-1] += line[1:]
		else:
			out.append(line)
	return "\r\n".join(out)


def test_all_day_event_uses_date_values():
	ics = _unfold(_schedule())
	assert "DTSTART;VALUE=DATE:20261017" in ics, ics
	assert "DTEND;VALUE=DATE:20261018" in ics, ics  # exclusive end: next day
	assert "TZID=" not in ics, ics
	assert "T000000" not in ics, ics


def test_timed_event_keeps_tzid():
	ics = _unfold(_schedule(start_time="12:00 PM", end_time="1:00 PM"))
	assert "DTSTART;TZID=Europe/Berlin:20261017T120000" in ics, ics
	assert "DTEND;TZID=Europe/Berlin:20261017T130000" in ics, ics
	assert "VALUE=DATE" not in ics, ics


def test_one_time_without_the_other_is_refused():
	for given, missing in (("start_time", "end_time"), ("end_time", "start_time")):
		for omitted in (None, ""):
			try:
				_schedule(**{given: "10:00 AM", missing: omitted})
			except ValueError as exc:
				assert f"{given} was passed without {missing}" in str(exc), exc
				assert "ics" not in CAPTURED
				continue
			raise AssertionError(f"expected ValueError for {given} without {missing}")


def test_end_not_after_start_is_refused():
	for kwargs, expected in (
		(
			{"start_time": "11:30 PM", "end_time": "12:30 AM"},
			"start on Thursday, 2026-12-17 at 11:30 PM and end on Thursday, 2026-12-17 at 12:30 AM",
		),
		({"start_time": "10:00 PM", "end_time": "12:00 AM"}, "ends at or after midnight, end_date is the next day"),
		({"end_time": "10:00 AM"}, "it has to end after it starts"),
		({"end_date": "2026-12-16"}, "end on Wednesday, 2026-12-16"),
	):
		try:
			_timed(**kwargs)
		except ValueError as exc:
			assert expected in str(exc), exc
			assert "ics" not in CAPTURED
			continue
		raise AssertionError(f"expected ValueError for {kwargs}")


def test_all_day_event_ending_before_it_starts_is_refused():
	try:
		_schedule(start_date="2026-12-17", end_date="2026-12-16")
	except ValueError as exc:
		assert "end_date, Wednesday, 2026-12-16, is before start_date, Thursday, 2026-12-17" in str(exc), exc
		assert "ics" not in CAPTURED
		return
	raise AssertionError("expected ValueError for an end_date before the start_date")


def test_event_past_midnight_ends_on_the_next_day():
	ics = _timed(start_time="11:30 PM", end_time="12:30 AM", end_date="2026-12-18")
	assert "DTSTART;TZID=Europe/Berlin:20261217T233000" in ics, ics
	assert "DTEND;TZID=Europe/Berlin:20261218T003000" in ics, ics


def test_event_in_the_hour_skipped_by_the_clock_change_is_created():
	ics = _timed(start_date="2027-03-28", end_date="2027-03-28", start_time="2:00 AM", end_time="3:00 AM")
	assert "DTSTART;TZID=Europe/Berlin:20270328T020000" in ics, ics
	assert "DTEND;TZID=Europe/Berlin:20270328T030000" in ics, ics


def test_invalid_timezone_raises():
	try:
		_schedule(timezone="Not/AZone")
	except ValueError:
		return
	raise AssertionError("expected ValueError for invalid timezone")


def test_omitted_timezone_falls_back_to_profile():
	ics = _unfold(_schedule(timezone=None))  # fake profile carries Europe/Berlin
	assert "DTSTART;VALUE=DATE:20261017" in ics, ics


class _FlakyNcImpl(_FakeNcImpl):
	"""Fails the first OCS call the way a dropped connection does."""

	def __init__(self):
		self.failed = False

	def ocs(self, method, path):
		if not self.failed:
			self.failed = True
			raise niquests.ConnectionError("connection reset")
		return super().ocs(method, path)


def test_event_survives_a_retried_organizer_lookup():
	sleep = cal.time.sleep
	cal.time.sleep = lambda seconds: None
	try:
		nc_clients.NextcloudApp = lambda: _FlakyNcImpl()
		tools = asyncio.run(cal.get_tools(_FlakyNcImpl()))
		wrapper = {t.name: t for t in tools}["schedule_event"].coroutine
		schedule_event_sync = inspect.getclosurevars(wrapper).nonlocals["schedule_event_sync"]
		CAPTURED.clear()
		schedule_event_sync("Personal", "Retry", "n/a", "2026-10-17", "2026-10-17", timezone="Europe/Berlin")
	finally:
		cal.time.sleep = sleep
		nc_clients.NextcloudApp = lambda: _FakeNcImpl()
	ics = _unfold(CAPTURED["ics"])
	assert "SUMMARY:Retry" in ics, ics
	assert 'ORGANIZER;CN="Payload Test":mailto:payload-test@example.com' in ics, ics


def _occurrences(ics, until):
	"""Start of every occurrence up to until, as a CalDAV client expands the event."""
	header = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//payload test//EN\r\n"
	calendar = ICalendar.from_ical(header + ics.rstrip("\r\n") + "\r\nEND:VCALENDAR\r\n")
	occurrences = recurring_ical_events.of(calendar).between(datetime(2026, 1, 1), until)
	return sorted(o["DTSTART"].dt for o in occurrences)


def _timed(**kwargs):
	args = {"start_date": "2026-12-17", "end_date": "2026-12-17", "start_time": "10:00 AM", "end_time": "11:00 AM"}
	args.update(kwargs)
	return _unfold(_schedule(**args))


def test_weekly_rule_repeats_on_the_start_weekday():
	ics = _timed(recurrence_rule="FREQ=WEEKLY;BYDAY=TH;COUNT=3")
	assert "RRULE:" in ics, ics
	starts = _occurrences(ics, datetime(2027, 6, 1))
	assert [f"{s:%A %Y-%m-%d %H:%M %Z}" for s in starts] == [
		"Thursday 2026-12-17 10:00 CET",
		"Thursday 2026-12-24 10:00 CET",
		"Thursday 2026-12-31 10:00 CET",
	], starts


def test_until_date_includes_that_day_and_is_sent_in_utc():
	# lower case and the RRULE: prefix are accepted; a bare UNTIL date is turned into the
	# end of that day in UTC, as RFC 5545 wants it next to a DTSTART with a TZID
	ics = _timed(recurrence_rule="RRULE:freq=weekly;byday=th;until=20261231")
	assert "UNTIL=20261231T225959Z" in ics, ics
	assert len(_occurrences(ics, datetime(2027, 6, 1))) == 3


def test_all_day_rule_keeps_until_a_date():
	rule = "FREQ=WEEKLY;UNTIL=20261231T120000Z"
	ics = _unfold(_schedule(start_date="2026-12-17", end_date="2026-12-17", recurrence_rule=rule))
	assert "DTSTART;VALUE=DATE:20261217" in ics, ics
	assert "RRULE:FREQ=WEEKLY;UNTIL=20261231" in ics.split("\r\n"), ics
	starts = [f"{s:%Y-%m-%d}" for s in _occurrences(ics, datetime(2027, 6, 1))]
	assert starts == ["2026-12-17", "2026-12-24", "2026-12-31"], starts


def test_start_off_the_rule_is_refused_before_anything_is_created():
	# the helpdesk case: "next week Thursday" worked out as Friday, 2026-12-18
	try:
		_timed(start_date="2026-12-18", end_date="2026-12-18", recurrence_rule="FREQ=WEEKLY;BYDAY=TH")
	except ValueError as exc:
		assert "Friday, 2026-12-18" in str(exc) and "Thursday, 2026-12-24" in str(exc), exc
		assert "ics" not in CAPTURED
		return
	raise AssertionError("expected ValueError for a start date the rule does not fall on")


def test_start_at_a_time_off_the_rule_names_both_times():
	# right weekday, wrong time: the message has to point at the time, not only the weekday
	try:
		_timed(recurrence_rule="FREQ=WEEKLY;BYDAY=TH;BYHOUR=9")
	except ValueError as exc:
		assert "Thursday, 2026-12-17 at 10:00" in str(exc) and "Thursday, 2026-12-24 at 09:00" in str(exc), exc
		assert "weekday and time" in str(exc), exc
		assert "ics" not in CAPTURED
		return
	raise AssertionError("expected ValueError for a start time the rule does not fall on")


def test_bad_rules_are_refused_before_anything_is_created():
	for rule in (
		"FREQ=SOMETIMES",
		"BYDAY=TH",  # no FREQ
		"every Thursday",
		"FREQ=HOURLY",
		"FREQ=WEEKLY;BYDAY=XX",
		"FREQ=WEEKLY;INTERVAL=0",
		"FREQ=WEEKLY;BYDAY=3TH",  # a numbered weekday needs FREQ=MONTHLY or YEARLY
		"FREQ=MONTHLY;BYDAY=-1TH",  # the last Thursday of December 2026 is the 31st, not the 17th
		"FREQ=WEEKLY;COUNT=3;UNTIL=20270101",
		"FREQ=WEEKLY;UNTIL=20261201",  # ends before the start
	):
		try:
			_timed(recurrence_rule=rule)
		except ValueError:
			assert "ics" not in CAPTURED, rule
			continue
		raise AssertionError(f"expected ValueError for {rule!r}")


def test_monthly_rule_on_a_numbered_weekday():
	ics = _timed(recurrence_rule="FREQ=MONTHLY;BYDAY=3TH;COUNT=3")  # 2026-12-17 is the third Thursday
	starts = [f"{s:%A %Y-%m-%d}" for s in _occurrences(ics, datetime(2027, 6, 1))]
	assert starts == ["Thursday 2026-12-17", "Thursday 2027-01-21", "Thursday 2027-02-18"], starts


def test_empty_rule_means_no_recurrence():
	assert "RRULE" not in _timed(recurrence_rule=" ")


def test_result_names_the_weekday():
	_timed(attendees=["alice@example.com"])
	assert CAPTURED["result"] == (
		'Created the event "Payload test" in the calendar "Personal" on Thursday, 2026-12-17, 10:00 AM to 11:00 AM'
		' (Europe/Berlin), with the attendees alice@example.com.'
	), CAPTURED["result"]
	_schedule()
	assert CAPTURED["result"] == (
		'Created the event "Payload test" in the calendar "Personal" on Saturday, 2026-10-17, all day.'
	), CAPTURED["result"]
	_schedule(start_date="2026-12-24", end_date="2026-12-26")
	assert "from Thursday, 2026-12-24 to Saturday, 2026-12-26, all day." in CAPTURED["result"], CAPTURED["result"]
	_timed(end_date="2026-12-18", end_time="1:30 AM")
	assert "from Thursday, 2026-12-17, 10:00 AM to Friday, 2026-12-18, 1:30 AM (Europe/Berlin)" in CAPTURED["result"], (
		CAPTURED["result"]
	)
	_timed(recurrence_rule="FREQ=WEEKLY;BYDAY=TH")
	assert CAPTURED["result"].endswith(", repeating FREQ=WEEKLY;BYDAY=TH."), CAPTURED["result"]


def test_tool_passes_the_rule_on_and_returns_what_was_created():
	nc_clients.NextcloudApp = lambda: _FakeNcImpl()
	tools = {t.name: t for t in asyncio.run(cal.get_tools(_FakeNcImpl()))}
	CAPTURED.clear()
	result = asyncio.run(tools["schedule_event"].coroutine(
		calendar_name="Personal", title="Sync", description="n/a", start_date="2026-12-17", end_date="2026-12-17",
		start_time="10:00 AM", end_time="10:30 AM", timezone="Europe/Berlin",
		recurrence_rule="FREQ=WEEKLY;INTERVAL=2;BYDAY=TH",
	))
	assert "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=TH" in _unfold(CAPTURED["ics"]), CAPTURED["ics"]
	assert result.startswith(
		'Created the event "Sync" in the calendar "Personal" on Thursday, 2026-12-17, 10:00 AM to 10:30 AM'
	), result


if __name__ == "__main__":
	if not os.environ.get("NEXTCLOUD_URL"):
		print("needs AppAPI env: set -a; source test.env; set +a")
		sys.exit(77)
	failed = 0
	for name, fn in sorted(globals().items()):
		if name.startswith("test_") and callable(fn):
			try:
				fn()
				print(f"PASS {name}")
			except AssertionError as exc:
				failed += 1
				print(f"FAIL {name}: {exc}")
	sys.exit(1 if failed else 0)
