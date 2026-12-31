# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""update_task and complete_task keep every component of a recurring task.

A recurring task is one VCALENDAR holding a master VTODO with the RRULE plus
one exception VTODO per moved occurrence, all sharing the UID. The previous
implementation round-tripped the calendar through the ics library, which
keeps a single todo per UID: the update reached only the exception, which
the caldav client merges back into the series — the master kept its old
title, dates and status while the tool reported success (#393).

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


def _series_ics(uid, master_lines, exception_lines=None, exception_first=False):
	exception_block = (
		'BEGIN:VTODO\r\nUID:' + uid + '\r\nDTSTAMP:20261201T000000Z\r\n'
		+ '\r\n'.join(exception_lines or []) + '\r\nEND:VTODO\r\n'
	)
	master_block = (
		'BEGIN:VTODO\r\nUID:' + uid + '\r\nDTSTAMP:20261201T000000Z\r\n'
		+ '\r\n'.join(master_lines) + '\r\nEND:VTODO\r\n'
	)
	inner = (exception_block + master_block) if exception_first else (master_block + exception_block)
	return 'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n' + inner + 'END:VCALENDAR\r\n'


def test_utc_until_does_not_strand_moved_exceptions():
	# dateutil refuses a timezone-free expansion when the rule carries a UTC
	# UNTIL: without normalizing the cutoff the positions come back empty
	# and the moved exception stays attached to its old date
	ics = _series_ics('until-utc',
		['SUMMARY:Weekly report', 'DUE;TZID=Europe/Berlin:20261204T100000',
		 'RRULE:FREQ=WEEKLY;UNTIL=20270129T090000Z'],
		['SUMMARY:Weekly report', 'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000',
		 'DUE;TZID=Europe/Berlin:20261212T100000'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(_FakeCalendar([todo]), 'until-utc', due_date="2026-12-18", due_time="10:00 AM") is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261225T100000' in written
	assert 'DUE;TZID=Europe/Berlin:20261226T100000' in written


def test_utc_stored_exception_shifts_in_wall_clock():
	# the series lives in UTC storage: the wall-clock delta must move the
	# occurrence in the series frame, then serialize back into UTC — across
	# the spring transition the same 10:00 Berlin wall is 08:00, not 09:00
	ics = _series_ics('utc-series',
		['SUMMARY:Weekly report', 'DUE:20270319T090000Z', 'RRULE:FREQ=WEEKLY'],
		['SUMMARY:Weekly report', 'RECURRENCE-ID:20270326T090000Z', 'DUE:20270327T090000Z'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'utc-series',
		due_date="2027-04-02", due_time="10:00 AM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	# 10:00 Berlin on 2027-04-09 is 08:00 UTC (CEST); absolute-time or
	# storage-zone arithmetic lands on 09:00Z, off every occurrence
	assert 'RECURRENCE-ID:20270409T080000Z' in written
	# the exception deadline keeps its own wall clock too: 10:00 Berlin
	# on 2027-04-10 is 08:00 UTC
	assert 'DUE:20270410T080000Z' in written


def test_allday_exception_first_keeps_the_requested_time():
	# an all-day series edited with a time becomes timed at that hour: date
	# arithmetic on the exception would truncate the sub-day delta and land
	# the recurrence id at midnight — whatever the component order
	for first in (False, True):
		ics = _series_ics('allday-order',
			['SUMMARY:Weekly chore', 'DUE;VALUE=DATE:20261204', 'RRULE:FREQ=WEEKLY'],
			['SUMMARY:Weekly chore', 'RECURRENCE-ID;VALUE=DATE:20261211', 'DUE;VALUE=DATE:20261212'],
			exception_first=first,
		)
		todo = _FakeTodo(ics)
		assert _update_task(
			_FakeCalendar([todo]), 'allday-order',
			due_date="2026-12-18", due_time="3:00 PM",
		) is True, f"exception_first={first}"
		written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
		assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261225T150000' in written, f"exception_first={first}: {written[:600]}"


def test_timed_conversion_rewrites_a_date_only_until():
	# RFC 5545 wants UNTIL in the same value type as the start: promoting an
	# all-day series to timed must turn the bare-date cutoff into the UTC
	# instant of its final day's end
	ics = _series_ics('until-date',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20261204', 'DUE;VALUE=DATE:20261204',
		 'RRULE:FREQ=WEEKLY;UNTIL=20261225'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'until-date',
		due_date="2026-12-18", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	# 2026-12-25 23:59:59 in Berlin (CET, UTC+1) is 22:59:59 UTC
	assert 'UNTIL=20261225T225959Z' in written, written[:600]


def test_allday_bare_edit_leaves_a_date_only_until_untouched():
	ics = _series_ics('until-date-stays',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20261204', 'DUE;VALUE=DATE:20261204',
		 'RRULE:FREQ=WEEKLY;UNTIL=20261225'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(_FakeCalendar([todo]), 'until-date-stays', due_date="2026-12-18") is True
	written = todo.saved[0]
	assert 'UNTIL=20261225' in written and 'UNTIL=20261225T' not in written



def test_timed_conversion_rewrites_date_only_exdate():
	# an excluded day must keep matching the occurrences it suppresses:
	# next to a zoned start the bare date no longer matches anything and
	# the skipped occurrence would come back
	ics = _series_ics('exdate-date',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20270108', 'DUE;VALUE=DATE:20270108',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270122'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'exdate-date',
		due_date="2027-01-15", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'EXDATE;TZID=Europe/Berlin:20270122T000000' in written, written[:600]
	assert 'EXDATE;VALUE=DATE' not in written


def test_allday_bare_edit_leaves_exdate_untouched():
	ics = _series_ics('exdate-stays',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20270108', 'DUE;VALUE=DATE:20270108',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270122'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(_FakeCalendar([todo]), 'exdate-stays', due_date="2027-01-15") is True
	written = todo.saved[0]
	assert 'EXDATE;VALUE=DATE:20270122' in written


def test_timed_conversion_rewrites_multivalue_exdate():
	ics = _series_ics('exdate-multi',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20270108', 'DUE;VALUE=DATE:20270108',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270122,20270129'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'exdate-multi',
		due_date="2027-01-15", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert '20270122T000000' in written and '20270129T000000' in written



def test_due_anchored_series_converts_exdate_to_the_due_time():
	# a series without DTSTART regenerates its occurrences from the master's
	# DUE: a deadline at 3pm puts them at 3pm, and an EXDATE pinned to
	# midnight would match none of them — the excluded day would come back
	ics = _series_ics('exdate-due-only',
		['SUMMARY:Weekly chore', 'DUE;VALUE=DATE:20270108',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270122'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'exdate-due-only',
		due_date="2027-01-15", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'EXDATE;TZID=Europe/Berlin:20270122T150000' in written, written[:600]
	assert 'EXDATE;VALUE=DATE' not in written


def test_dtstart_anchored_series_keeps_exdate_at_the_pinned_midnight():
	# with a start the occurrences land where the converted start pins
	# them — midnight — not at the deadline's time
	ics = _series_ics('exdate-anchored',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20270108', 'DUE;VALUE=DATE:20270108',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270122'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'exdate-anchored',
		due_date="2027-01-15", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'EXDATE;TZID=Europe/Berlin:20270122T000000' in written, written[:600]


def test_exdate_conversion_keeps_midnight_over_a_skipped_one():
	# America/Santiago jumps past midnight on 2027-09-05: a series starting
	# that day stores its start at the written midnight, and converting an
	# exclusion through the timezone would land on the first valid clock
	# time — 01:00 — missing every midnight occurrence after it
	ics = _series_ics('exdate-dst-midnight',
		['SUMMARY:Weekly chore', 'DTSTART;VALUE=DATE:20270905', 'DUE;VALUE=DATE:20270905',
		 'RRULE:FREQ=WEEKLY', 'EXDATE;VALUE=DATE:20270912'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'exdate-dst-midnight',
		due_date="2027-09-15", due_time="3:00 PM", timezone='America/Santiago',
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'EXDATE;TZID=America/Santiago:20270912T000000' in written, written[:700]


def test_timed_conversion_counts_the_final_day_for_membership():
	# the saved rule keeps the whole final day of a date-only UNTIL: the
	# membership expansion must see that day too, or an override moving onto
	# it keeps its old recurrence id while its occurrence exists
	ics = _series_ics('until-final-day',
		['SUMMARY:x', 'DUE;TZID=Europe/Berlin:20261204T100000',
		 'RRULE:FREQ=WEEKLY;UNTIL=20261225'],
		['SUMMARY:x', 'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000',
		 'DUE;TZID=Europe/Berlin:20261212T100000'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'until-final-day',
		due_date="2026-12-18", due_time="3:00 PM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	# weekly from Dec 18: the exception's occurrence lands on Dec 25, the
	# final included day — not stranded at Dec 11
	assert 'RECURRENCE-ID;TZID=Europe/Berlin:20261225T150000' in written, written[:600]


def test_fallback_ambiguous_hour_serializes_the_first_instant():
	# 02:30 in Europe/Berlin repeats on 2026-10-25 (fall-back): RFC 5545
	# resolves an ambiguous zoned time to the first instant it names
	ics = _series_ics('fallback-series',
		['SUMMARY:x', 'DUE;TZID=Europe/Berlin:20261011T023000', 'RRULE:FREQ=WEEKLY'],
		['SUMMARY:x', 'RECURRENCE-ID:20261018T003000Z', 'DUE:20261018T033000Z'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(
		_FakeCalendar([todo]), 'fallback-series',
		due_date="2026-10-18", due_time="2:30 AM",
	) is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	# first 02:30 on Oct 25 is 00:30Z (CEST); the second one, 01:30Z, is off
	# the generated occurrence
	assert 'RECURRENCE-ID:20261025T003000Z' in written, written[:600]


def test_rdate_period_does_not_block_the_edit():
	# a period-valued RDATE decodes as a tuple: it has no date form to
	# convert and must survive the edit untouched
	ics = _series_ics('rdate-period',
		['SUMMARY:x', 'DUE;TZID=Europe/Berlin:20270108T100000', 'RRULE:FREQ=WEEKLY',
		 'RDATE;VALUE=PERIOD:20270123T100000Z/PT1H'],
	)
	todo = _FakeTodo(ics)
	assert _update_task(_FakeCalendar([todo]), 'rdate-period', due_date="2027-01-15") is True
	written = todo.saved[0].replace('\r\n ', '').replace('\r\n\t', '')
	assert 'DUE;TZID=Europe/Berlin:20270115T000000' in written
	assert '20270123T100000Z/PT1H' in written, written[:600]




def _series_listing(master_first: bool) -> str:
	master = (
		'BEGIN:VTODO\r\nUID:series-9\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:Master title\r\nSTATUS:NEEDS-ACTION\r\nRRULE:FREQ=WEEKLY\r\n'
		'DUE;TZID=Europe/Berlin:20261204T100000\r\nEND:VTODO\r\n'
	)
	exception = (
		'BEGIN:VTODO\r\nUID:series-9\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:Master title\r\nSTATUS:COMPLETED\r\n'
		'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000\r\n'
		'DUE;TZID=Europe/Berlin:20261212T100000\r\nEND:VTODO\r\n'
	)
	parts = [master, exception] if master_first else [exception, master]
	return (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		+ ''.join(parts)
		+ 'END:VCALENDAR\r\n'
	)


def _list_tasks(calendar, *args, **kwargs):
	return _sync_tool(calendar, "list_tasks", "list_tasks_sync")(*args, **kwargs)


def test_list_tasks_reports_the_master_when_an_exception_follows_it():
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(_series_listing(master_first=True))]))
	assert len(tasks) == 1
	assert tasks[0]['status'] == 'NEEDS-ACTION', tasks[0]
	assert tasks[0]['summary'] == 'Master title'
	assert tasks[0]['due'].startswith('2026-12-04T10:00:00'), tasks[0]['due']


def test_list_tasks_reports_the_master_when_it_follows_the_exception():
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(_series_listing(master_first=False))]))
	assert len(tasks) == 1
	assert tasks[0]['status'] == 'NEEDS-ACTION', tasks[0]
	assert tasks[0]['due'].startswith('2026-12-04T10:00:00'), tasks[0]['due']


def test_list_tasks_falls_back_to_the_exception_without_a_master():
	exception_only = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:series-orphan\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:Orphan occurrence\r\nSTATUS:COMPLETED\r\n'
		'RECURRENCE-ID;TZID=Europe/Berlin:20261211T100000\r\nEND:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(exception_only)]))
	assert len(tasks) == 1
	assert tasks[0]['summary'] == 'Orphan occurrence'
	assert tasks[0]['status'] == 'COMPLETED'



def test_list_tasks_computes_the_deadline_of_a_duration_based_task():
	ics = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:dur-1\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:two hours\r\nDTSTART:20261210T100000Z\r\nDURATION:PT2H\r\n'
		'END:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(ics)]))
	assert len(tasks) == 1
	assert tasks[0]['due'] == '2026-12-10T12:00:00+00:00', tasks[0]['due']


def test_list_tasks_reports_no_deadline_when_none_exists():
	ics = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:plain-1\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:no deadline\r\nEND:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(ics)]))
	assert len(tasks) == 1
	assert tasks[0]['due'] is None


def test_list_tasks_normalizes_lowercase_status_values():
	ics = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:lower-1\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:stored lowercase\r\nSTATUS:completed\r\nEND:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(ics)]), include_completed=True)
	assert len(tasks) == 1
	assert tasks[0]['status'] == 'COMPLETED', tasks[0]['status']



def test_list_tasks_reports_no_deadline_for_a_start_only_task():
	ics = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:start-only-1\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:start only\r\nDTSTART;TZID=Europe/Berlin:20270108T100000\r\n'
		'END:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(ics)]))
	assert len(tasks) == 1
	assert tasks[0]['due'] is None, tasks[0]['due']


def test_list_tasks_reports_no_deadline_for_a_date_only_start():
	ics = (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n'
		'BEGIN:VTODO\r\nUID:start-only-2\r\nDTSTAMP:20261201T000000Z\r\n'
		'SUMMARY:date start only\r\nDTSTART;VALUE=DATE:20270108\r\n'
		'END:VTODO\r\nEND:VCALENDAR\r\n'
	)
	tasks = _list_tasks(_FakeCalendar([_FakeTodo(ics)]))
	assert len(tasks) == 1
	assert tasks[0]['due'] is None, tasks[0]['due']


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
