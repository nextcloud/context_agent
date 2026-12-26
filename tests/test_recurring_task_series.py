# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""update_task and complete_task keep every component of a recurring task.

A recurring task is one VCALENDAR holding a master VTODO with the RRULE plus
one exception VTODO per moved occurrence, all sharing the UID. The previous
implementation round-tripped the calendar through the ics library, which
keeps a single todo per UID: serializing wrote back one component and the
series was gone (#393).

Run standalone:

	PYTHONPATH=. python tests/test_recurring_task_series.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar as cal  # noqa: E402
from ex_app.lib import nc_clients  # noqa: E402

# A weekly task whose second occurrence was moved by one day: one master
# VTODO with the RRULE and one RECURRENCE-ID exception sharing the UID.
SERIES_ICS = (
	'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
	'BEGIN:VTODO\r\nUID:series-1\r\nDTSTAMP:20261201T000000Z\r\n'
	'SUMMARY:Weekly report\r\nDUE;TZID=Europe/Berlin:20261204T100000\r\n'
	'RRULE:FREQ=WEEKLY\r\nEND:VTODO\r\n'
	'BEGIN:VTODO\r\nUID:series-1\r\nDTSTAMP:20261201T000000Z\r\n'
	'SUMMARY:Weekly report\r\nRECURRENCE-ID;TZID=Europe/Berlin:20261211T100000\r\n'
	'DUE;TZID=Europe/Berlin:20261212T100000\r\nEND:VTODO\r\nEND:VCALENDAR\r\n'
)

SINGLE_ICS = (
	'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
	'BEGIN:VTODO\r\nUID:single-1\r\nDTSTAMP:20261201T000000Z\r\n'
	'SUMMARY:One off\r\nEND:VTODO\r\nEND:VCALENDAR\r\n'
)


class _FakeTodo:
	def __init__(self, data):
		self.data = data
		self.saved = []
		self.save_kwargs = {}

	def save(self, **kwargs):
		self.saved.append(self.data)
		self.save_kwargs = kwargs

	def delete(self):
		self.deleted = True


class _FakeCalendar:
	name = "Personal"

	def __init__(self, todos):
		self._todos = todos

	def todos(self):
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
			return "recurring-task-test"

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


def test_update_task_keeps_the_rrule_master_and_the_exceptions():
	todo = _FakeTodo(SERIES_ICS)
	assert _update_task(_FakeCalendar([todo]), "series-1", title="Renamed") is True
	assert len(todo.saved) == 1
	written = todo.saved[0]
	assert 'RRULE:FREQ=WEEKLY' in written
	assert 'RECURRENCE-ID' in written
	assert written.count('BEGIN:VTODO') == 2
	assert written.count('SUMMARY:Renamed') == 2


def test_update_task_due_date_rewrites_the_due_but_keeps_the_series():
	todo = _FakeTodo(SERIES_ICS)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-20") is True
	written = todo.saved[0]
	assert 'RRULE:FREQ=WEEKLY' in written
	assert 'RECURRENCE-ID' in written
	assert written.count('BEGIN:VTODO') == 2
	assert written.count('DUE') == 2
	# the save writes the full series, not a single merged occurrence
	assert todo.save_kwargs.get('only_this_recurrence') is False


def test_update_task_due_date_shifts_exceptions_by_the_master_delta():
	# master moves from Fri Dec 4 10:00 to Dec 20 00:00 local: +15 days 14 hours.
	# The exception's own deadline keeps that offset instead of inheriting the
	# master's exact date, and the DUE-anchored recurrence id moves along.
	todo = _FakeTodo(SERIES_ICS)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-20") is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20261220T000000' in written
	assert 'DUE;TZID=Europe/Berlin:20261228T000000' in written
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261227T000000' in written


def test_update_task_due_date_keeps_recurrence_ids_of_dtstart_anchored_series():
	# with DTSTART present the generated occurrences do not move with DUE,
	# so recurrence ids must stay at their original times
	anchored = SERIES_ICS.replace(
		'RRULE:FREQ=WEEKLY',
		'DTSTART;TZID=Europe/Berlin:20261204T100000\r\nRRULE:FREQ=WEEKLY',
	)
	todo = _FakeTodo(anchored)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-20") is True
	written = todo.saved[0]
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000' in written
	assert 'DUE;TZID=Europe/Berlin:20261228T000000' in written


def test_update_task_due_date_does_not_detach_exceptions_of_fixed_weekday_series():
	# BYDAY=FR pins the generated occurrences to Fridays: moving the master
	# deadline to a Saturday cannot move the series, so the moved occurrence
	# keeps its Friday recurrence id and its own deadline instead of being
	# shifted onto a weekday the rule never generates.
	pinned = SERIES_ICS.replace('RRULE:FREQ=WEEKLY', 'RRULE:FREQ=WEEKLY;BYDAY=FR')
	todo = _FakeTodo(pinned)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-05") is True
	written = todo.saved[0]
	assert 'DUE;TZID=Europe/Berlin:20261205T000000' in written
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000' in written
	assert 'DUE;TZID=Europe/Berlin:20261212T100000' in written


def test_update_task_due_date_shifts_pinned_exceptions_when_the_delta_is_aligned():
	# moving the master deadline by exactly two weeks keeps the Friday series
	# coherent: the shifted recurrence id lands on a generated Friday, so the
	# moved occurrence follows instead of keeping an id no occurrence matches
	pinned = SERIES_ICS.replace('RRULE:FREQ=WEEKLY', 'RRULE:FREQ=WEEKLY;BYDAY=FR')
	todo = _FakeTodo(pinned)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-18") is True
	written = todo.saved[0]
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261225T000000' in written
	assert 'DUE;TZID=Europe/Berlin:20261226T000000' in written


def test_update_task_due_date_keeps_recurrence_id_params_when_shifting():
	# RANGE=THISANDFUTURE modifies every later occurrence: shifting the
	# recurrence id must not silently degrade it to a single-occurrence override
	ranged = SERIES_ICS.replace(
		'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000',
		'RECURRENCE-ID;TZID=Europe/Berlin;RANGE=THISANDFUTURE:20261211T100000',
	)
	todo = _FakeTodo(ranged)
	assert _update_task(_FakeCalendar([todo]), "series-1", due_date="2026-12-20") is True
	written = todo.saved[0]
	assert 'RANGE=THISANDFUTURE' in written
	assert 'RECURRENCE-ID' in written and '20261227T000000' in written


def test_complete_task_marks_every_component_and_keeps_the_series():
	todo = _FakeTodo(SERIES_ICS)
	assert _complete_task(_FakeCalendar([todo]), "series-1") is True
	written = todo.saved[0]
	assert 'RRULE:FREQ=WEEKLY' in written
	assert 'RECURRENCE-ID' in written
	assert written.count('BEGIN:VTODO') == 2
	assert written.count('STATUS:COMPLETED') == 2
	assert written.count('COMPLETED:') == 2


def test_update_task_on_a_single_todo_still_works():
	todo = _FakeTodo(SINGLE_ICS)
	assert _update_task(_FakeCalendar([todo]), "single-1", title="Now this") is True
	written = todo.saved[0]
	assert 'SUMMARY:Now this' in written


def test_unknown_uid_writes_nothing_and_returns_false():
	todo = _FakeTodo(SERIES_ICS)
	assert _update_task(_FakeCalendar([todo]), "nobody", title="x") is False
	assert _complete_task(_FakeCalendar([todo]), "nobody") is False
	assert todo.saved == []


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
