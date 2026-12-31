# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""update_task keeps the temporal value types of all-day tasks consistent.

CalDAV rejects a component whose DTSTART and DUE mix DATE and DATE-TIME with
a 415, and a series whose RECURRENCE-ID type does not match the series. A
bare due_date is a day-level deadline: it is written VALUE=DATE when nothing
in the series carries a time, while a series holding any timed value stays
timed. Ported from the closed #394 and extended to recurring series.

Run standalone:

	PYTHONPATH=. python tests/test_update_task_allday.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar as cal  # noqa: E402
from ex_app.lib import nc_clients  # noqa: E402

ALLDAY_TODO = (
	"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
	"BEGIN:VTODO\r\nUID:allday-1\r\nDTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:buy presents\r\n"
	"DTSTART;VALUE=DATE:20261224\r\n"
	"DUE;VALUE=DATE:20261225\r\n"
	"END:VTODO\r\nEND:VCALENDAR\r\n"
)

# An all-day weekly series whose second occurrence was moved by one day.
ALLDAY_SERIES = (
	"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
	"BEGIN:VTODO\r\nUID:allday-series\r\nDTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:Weekly chore\r\n"
	"DTSTART;VALUE=DATE:20261204\r\n"
	"DUE;VALUE=DATE:20261204\r\n"
	"RRULE:FREQ=WEEKLY\r\nEND:VTODO\r\n"
	"BEGIN:VTODO\r\nUID:allday-series\r\nDTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:Weekly chore\r\n"
	"RECURRENCE-ID;VALUE=DATE:20261211\r\n"
	"DUE;VALUE=DATE:20261212\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"
)

# A timed weekly series crossing the spring daylight-saving transition:
# Europe/Berlin switches from CET to CEST on 2027-03-28.
DST_SERIES = (
	"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
	"BEGIN:VTODO\r\nUID:dst-series\r\nDTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:Weekly report\r\n"
	"DUE;TZID=Europe/Berlin:20270319T100000\r\n"
	"RRULE:FREQ=WEEKLY\r\nEND:VTODO\r\n"
	"BEGIN:VTODO\r\nUID:dst-series\r\nDTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:Weekly report\r\n"
	"RECURRENCE-ID;TZID=Europe/Berlin:20270326T100000\r\n"
	"DUE;TZID=Europe/Berlin:20270327T100000\r\nEND:VTODO\r\nEND:VCALENDAR\r\n"
)


class _FakeTodo:
	def __init__(self, data):
		self.data = data
		self.saved = []
		self.save_kwargs = {}

	def save(self, **kwargs):
		self.saved.append(self.data)
		self.save_kwargs = kwargs


class _FakeCalendar:
	name = "Personal"

	def __init__(self, todos):
		self._todos = todos

	def get_todos(self, include_completed=False, **kwargs):
		return self._todos


class _FakePrincipal:
	def __init__(self, calendars):
		self._calendars = calendars

	def calendars(self):
		return self._calendars


class _FakeCal:
	def __init__(self, principal):
		self._principal = principal

	def principal(self):
		return self._principal


class _FakeSyncNc:
	def __init__(self, calendar):
		self.cal = _FakeCal(_FakePrincipal([calendar]))

	def set_user(self, user):
		pass

	@property
	def user(self):
		async def _u():
			return "allday-test"

		return _u()

	def ocs(self, method, path):
		return {'timezone': "Europe/Berlin"}


def _sync_tool(calendar, tool_name, sync_name):
	nc = _FakeSyncNc(calendar)
	original = nc_clients.NextcloudApp
	nc_clients.NextcloudApp = lambda *a, **k: nc
	try:
		tools = {t.name: t for t in asyncio.run(cal.get_tools(nc))}
	finally:
		nc_clients.NextcloudApp = original
	return inspect.getclosurevars(tools[tool_name].coroutine).nonlocals[sync_name]


def _update_task(calendar, *args, **kwargs):
	return _sync_tool(calendar, "update_task", "update_task_sync")("Personal", *args, **kwargs)


def _complete_task(calendar, *args, **kwargs):
	return _sync_tool(calendar, "complete_task", "complete_task_sync")("Personal", *args, **kwargs)


def test_title_edit_keeps_allday_types():
	todo = _FakeTodo(ALLDAY_TODO)
	assert _update_task(_FakeCalendar([todo]), "allday-1", title="Renamed") is True
	written = todo.saved[0]
	assert 'DUE;VALUE=DATE:20261225' in written
	assert 'DTSTART;VALUE=DATE:20261224' in written


def test_completion_keeps_allday_types():
	todo = _FakeTodo(ALLDAY_TODO)
	assert _complete_task(_FakeCalendar([todo]), "allday-1") is True
	written = todo.saved[0]
	assert 'DUE;VALUE=DATE:20261225' in written
	assert 'DTSTART;VALUE=DATE:20261224' in written


def test_bare_due_date_stays_value_date_and_saves():
	# the 415 regression: writing a localized midnight into the master while
	# DTSTART stayed a plain date mixed the types the server rejects
	todo = _FakeTodo(ALLDAY_TODO)
	assert _update_task(_FakeCalendar([todo]), "allday-1", due_date="2026-12-30") is True
	written = todo.saved[0]
	assert 'DUE;VALUE=DATE:20261230' in written
	assert 'DTSTART;VALUE=DATE' in written
	assert 'TZID' not in written


def test_due_date_with_time_converts_dtstart_to_timed_midnight():
	# an explicit time makes the deadline a timed one: DTSTART must follow
	# inside the same component or the server rejects the mixed types
	todo = _FakeTodo(ALLDAY_TODO)
	assert _update_task(_FakeCalendar([todo]), "allday-1", due_date="2026-12-30", due_time="3:00 PM") is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20261230T150000' in written
	assert 'DTSTART;TZID=Europe/Berlin:20261224T000000' in written
	assert 'VALUE=DATE' not in written.replace('VALUE=DATE-TIME', '')


def test_allday_series_edit_keeps_every_type_a_date():
	todo = _FakeTodo(ALLDAY_SERIES)
	assert _update_task(_FakeCalendar([todo]), "allday-series", due_date="2026-12-18") is True
	written = todo.saved[0]
	assert 'DUE;VALUE=DATE:20261218' in written
	assert 'RECURRENCE-ID;VALUE=DATE' in written
	assert 'TZID' not in written
	assert written.count('BEGIN:VTODO') == 2


def test_dst_delta_is_computed_in_wall_clock_time():
	# moving the master from 2027-03-19 to 2027-04-02 crosses the spring
	# transition: absolute-time arithmetic measures one hour less and the
	# exception lands at 09:00, off every occurrence the rule generates
	todo = _FakeTodo(DST_SERIES)
	assert _update_task(
		_FakeCalendar([todo]), "dst-series",
		due_date="2027-04-02", due_time="10:00 AM",
	) is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20270402T100000' in written
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20270409T100000' in written
	# the exception's own deadline keeps the same wall clock too
	assert 'DUE;TZID=Europe/Berlin:20270410T100000' in written


def test_timed_midnight_utc_due_is_not_mistaken_for_allday():
	# a midnight-UTC datetime is a timed value: editing must not flatten it
	# into a day-level date
	timed_midnight = ALLDAY_TODO.replace(
		"DUE;VALUE=DATE:20261225", "DUE:20261225T000000Z"
	).replace(
		"DTSTART;VALUE=DATE:20261224\r\n", ""
	)
	todo = _FakeTodo(timed_midnight)
	assert _update_task(_FakeCalendar([todo]), "allday-1", due_date="2026-12-30") is True
	written = todo.saved[0]
	assert 'VALUE=DATE:' not in written
	# the bare input lands at local midnight because the task is a timed one
	assert 'DUE;TZID=Europe/Berlin:20261230T000000' in written or 'DUE:20261230T000000Z' in written.replace('+0100', 'Z') or 'T000000' in written


def test_mixed_original_goes_consistently_timed_on_a_date_edit():
	# pre-existing mixed data (timed DUE, day-level DTSTART): stripping the
	# timed due would lose information, so a bare-date edit keeps the series
	# timed and aligns the start instead of converting anything to a date
	mixed = ALLDAY_TODO.replace("DUE;VALUE=DATE:20261225", "DUE;TZID=Europe/Berlin:20261225T100000")
	todo = _FakeTodo(mixed)
	assert _update_task(_FakeCalendar([todo]), "allday-1", due_date="2026-12-30") is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20261230T000000' in written
	assert 'DTSTART;TZID=Europe/Berlin:20261224T000000' in written
	assert 'VALUE=DATE:' not in written


def test_title_only_edit_leaves_mixed_types_untouched():
	# without a deadline edit the temporal values are nobody's business:
	# icalendar round-trips them as they are
	mixed = ALLDAY_TODO.replace("DUE;VALUE=DATE:20261225", "DUE;TZID=Europe/Berlin:20261225T100000")
	todo = _FakeTodo(mixed)
	assert _update_task(_FakeCalendar([todo]), "allday-1", title="Renamed") is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20261225T100000' in written
	assert 'DTSTART;VALUE=DATE:20261224' in written



if __name__ == "__main__":
	failed = 0
	for name, fn in sorted(globals().items()):
		if name.startswith("test_") and callable(fn):
			try:
				fn()
				print(f"PASS {name}")
			except Exception as exc:
				failed += 1
				print(f"FAIL {name}: {type(exc).__name__}: {exc}")
	sys.exit(1 if failed else 0)
