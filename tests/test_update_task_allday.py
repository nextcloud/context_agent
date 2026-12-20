# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""update_task and complete_task must keep the all-day VALUE=DATE tag on DUE/DTSTART.

The ics round-trip flattens DATE-typed properties to a midnight-UTC datetime, so
editing an all-day task's title turned its due date into a timed midnight and the
day could shift back in non-UTC zones (issue #391).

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
	"BEGIN:VCALENDAR\r\n"
	"VERSION:2.0\r\n"
	"PRODID:-//Nextcloud Tasks//EN\r\n"
	"BEGIN:VTODO\r\n"
	"UID:task-allday\r\n"
	"DTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:buy presents\r\n"
	"DUE;VALUE=DATE:20261225\r\n"
	"END:VTODO\r\n"
	"END:VCALENDAR\r\n"
)

TIMED_TODO = (
	"BEGIN:VCALENDAR\r\n"
	"VERSION:2.0\r\n"
	"PRODID:-//Nextcloud Tasks//EN\r\n"
	"BEGIN:VTODO\r\n"
	"UID:task-timed\r\n"
	"DTSTAMP:20261201T000000Z\r\n"
	"SUMMARY:call dentist\r\n"
	"DUE:20261225T140000Z\r\n"
	"END:VTODO\r\n"
	"END:VCALENDAR\r\n"
)


class _FakeTodo:
	def __init__(self, data):
		self.data = data
		self.saved = False

	def save(self):
		self.saved = True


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
	def __init__(self, calendars):
		self._calendars = calendars

	def principal(self):
		return _FakePrincipal(self._calendars)


class _FakeNcSync:
	def __init__(self, calendars):
		self.cal = _FakeCal(calendars)

	def set_user(self, user):
		pass


class _FakeNcAsync:
	@property
	def user(self):
		async def _u():
			return "allday-test"

		return _u()


def _sync_fn(tool_name, sync_name, todos):
	nc_clients.NextcloudApp = lambda: _FakeNcSync([_FakeCalendar(todos)])
	tools = asyncio.run(cal.get_tools(_FakeNcAsync()))
	by_name = {t.name: t for t in tools}
	wrapper = getattr(by_name[tool_name], "coroutine", None) or by_name[tool_name].func
	return inspect.getclosurevars(wrapper).nonlocals[sync_name]


def test_update_title_keeps_allday_due():
	todo = _FakeTodo(ALLDAY_TODO)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", title="buy gifts") is True
	assert todo.saved
	assert "DUE;VALUE=DATE:20261225" in todo.data, todo.data
	assert "SUMMARY:buy gifts" in todo.data, todo.data


def test_complete_keeps_allday_due():
	todo = _FakeTodo(ALLDAY_TODO)
	complete = _sync_fn("complete_task", "complete_task_sync", [todo])
	assert complete(calendar_name="Personal", task_uid="task-allday") is True
	assert "DUE;VALUE=DATE:20261225" in todo.data, todo.data
	assert "COMPLETED" in todo.data, todo.data


def test_new_due_replaces_allday_with_timed():
	todo = _FakeTodo(ALLDAY_TODO)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", due_date="2027-01-10", due_time="9:00 AM", timezone="Europe/Berlin") is True
	assert "DUE;VALUE=DATE" not in todo.data, todo.data
	assert "DUE:20270110T" in todo.data, todo.data


def test_timed_midnight_utc_due_stays_timed():
	timed_midnight = ALLDAY_TODO.replace("DUE;VALUE=DATE:20261225", "DUE:20261225T000000Z")
	todo = _FakeTodo(timed_midnight)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", title="still timed") is True
	assert "DUE;VALUE=DATE" not in todo.data, todo.data


def test_timed_due_untouched():
	todo = _FakeTodo(TIMED_TODO)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-timed", title="call doctor") is True
	assert "DUE:20261225T140000Z" in todo.data, todo.data


def test_folded_lowercase_and_params_allday_due():
	folded = ALLDAY_TODO.replace(
		"DUE;VALUE=DATE:20261225\r\n",
		"due;value=date;x-custom=1:20261\r\n 225\r\n",
	)
	todo = _FakeTodo(folded)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", title="folded") is True
	assert todo.data.upper().count("DUE") >= 1, todo.data
	assert "DUE;VALUE=DATE:20261225" in todo.data.upper(), todo.data


def test_description_text_is_not_rewritten():
	with_note = ALLDAY_TODO.replace(
		"SUMMARY:buy presents\r\n",
		"SUMMARY:buy presents\r\nDESCRIPTION:remember DUE:20261225T000000Z literally\r\n",
	)
	todo = _FakeTodo(with_note)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", title="keep note") is True
	assert "DUE:20261225T000000Z" in todo.data, todo.data
	assert "DUE;VALUE=DATE:20261225" in todo.data, todo.data


def test_timed_due_on_allday_start_stays_consistent():
	both = ALLDAY_TODO.replace(
		"SUMMARY:buy presents\r\n",
		"SUMMARY:buy presents\r\nDTSTART;VALUE=DATE:20261224\r\n",
	)
	todo = _FakeTodo(both)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", due_date="2027-01-10", due_time="9:00 AM", timezone="Europe/Berlin") is True
	# CalDAV rejects a DATE + DATE-TIME mix: the timed due migrates the start
	assert "DUE;VALUE=DATE" not in todo.data, todo.data
	assert "DTSTART;VALUE=DATE" not in todo.data, todo.data
	assert "DTSTART:" in todo.data and "DUE:20270110T" in todo.data, todo.data


def test_start_and_due_both_restored():
	both = ALLDAY_TODO.replace(
		"SUMMARY:buy presents\r\n",
		"SUMMARY:buy presents\r\nDTSTART;VALUE=DATE:20261224\r\n",
	)
	todo = _FakeTodo(both)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", title="keep both") is True
	assert "DUE;VALUE=DATE:20261225" in todo.data, todo.data
	assert "DTSTART;VALUE=DATE:20261224" in todo.data, todo.data


def test_timed_due_pins_start_to_local_midnight():
	both = ALLDAY_TODO.replace(
		"SUMMARY:buy presents\r\n",
		"SUMMARY:buy presents\r\nDTSTART;VALUE=DATE:20261224\r\n",
	)
	todo = _FakeTodo(both)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", due_date="2026-12-26", due_time="9:00 AM", timezone="America/Los_Angeles") is True
	# Dec 24 midnight in Los Angeles is 08:00Z; the UTC-midnight serialization
	# ics produces would fall on Dec 23 local
	assert "DTSTART:20261224T080000Z" in todo.data, todo.data
	assert "DUE:20261226T170000Z" in todo.data, todo.data


def test_due_date_only_keeps_allday_due():
	todo = _FakeTodo(ALLDAY_TODO)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", due_date="2027-01-10", timezone="Europe/Berlin") is True
	assert "DUE;VALUE=DATE:20270110" in todo.data, todo.data


def test_new_due_date_only_serializes_as_date():
	no_due = ALLDAY_TODO.replace("DUE;VALUE=DATE:20261225\r\n", "")
	todo = _FakeTodo(no_due)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-allday", due_date="2027-01-10", timezone="Europe/Berlin") is True
	assert "DUE;VALUE=DATE:20270110" in todo.data, todo.data


def test_recurrence_exception_keeps_its_times():
	series = (
		"BEGIN:VCALENDAR\r\n"
		"VERSION:2.0\r\n"
		"PRODID:-//Nextcloud Tasks//EN\r\n"
		"BEGIN:VTODO\r\n"
		"UID:task-recur\r\n"
		"DTSTAMP:20261201T000000Z\r\n"
		"SUMMARY:series\r\n"
		"DTSTART;VALUE=DATE:20261225\r\n"
		"DUE;VALUE=DATE:20261226\r\n"
		"END:VTODO\r\n"
		"BEGIN:VTODO\r\n"
		"UID:task-recur\r\n"
		"DTSTAMP:20261201T000000Z\r\n"
		"RECURRENCE-ID:20261228T000000Z\r\n"
		"DTSTART:20261228T130000Z\r\n"
		"DUE:20261229T140000Z\r\n"
		"END:VTODO\r\n"
		"END:VCALENDAR\r\n"
	)
	todo = _FakeTodo(series)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	assert update(calendar_name="Personal", task_uid="task-recur", title="renamed") is True
	assert "DTSTART:20261228T130000Z" in todo.data, todo.data
	assert "DUE:20261229T140000Z" in todo.data, todo.data


def test_exception_due_date_only_keeps_requested_day():
	series = (
		"BEGIN:VCALENDAR\r\n"
		"VERSION:2.0\r\n"
		"PRODID:-//Nextcloud Tasks//EN\r\n"
		"BEGIN:VTODO\r\n"
		"UID:task-recur\r\n"
		"DTSTAMP:20261201T000000Z\r\n"
		"SUMMARY:series\r\n"
		"DUE;VALUE=DATE:20261226\r\n"
		"END:VTODO\r\n"
		"BEGIN:VTODO\r\n"
		"UID:task-recur\r\n"
		"DTSTAMP:20261201T000000Z\r\n"
		"RECURRENCE-ID;VALUE=DATE:20261228\r\n"
		"DUE;VALUE=DATE:20261228\r\n"
		"END:VTODO\r\n"
		"END:VCALENDAR\r\n"
	)
	todo = _FakeTodo(series)
	update = _sync_fn("update_task", "update_task_sync", [todo])
	# Tokyo is +9: local midnight serializes to the previous UTC date, and ics
	# keeps the exception (last VTODO of the shared UID) rather than the master
	assert update(calendar_name="Personal", task_uid="task-recur", due_date="2027-01-10", timezone="Asia/Tokyo") is True
	assert "DUE;VALUE=DATE:20270110" in todo.data, todo.data
	assert "DUE:20270109T" not in todo.data, todo.data


if __name__ == "__main__":
	for name, fn in sorted(list(globals().items())):
		if name.startswith("test_") and callable(fn):
			fn()
			print(f"ok {name}")
