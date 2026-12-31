# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Task tools must reach COMPLETED todos (issue #362).

Run standalone:

	PYTHONPATH=. python tests/test_tasks_include_completed.py

or via pytest when available. The CalDAV layer is faked: get_todos mirrors the
real server-side filtering — only pending tasks unless include_completed=True.
"""
import asyncio
import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
	import pytest
except ImportError:  # standalone mode, see __main__ block
	pytest = None

from ex_app.lib.all_tools import calendar as cal  # noqa: E402
from ex_app.lib import nc_clients  # noqa: E402


def _vtodo(uid, status, summary='a task'):
	return (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VTODO\r\n'
		f'UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nSUMMARY:{summary}\r\nSTATUS:{status}\r\n'
		'END:VTODO\r\nEND:VCALENDAR\r\n'
	)


class _FakeTodo:
	def __init__(self, data):
		self.data = data
		self.deleted = False
		self.saved = 0

	def save(self, **kwargs):
		self.saved += 1

	def delete(self):
		self.deleted = True


class _FakeCalendar:
	name = 'Personal'

	def __init__(self, todos):
		self._todos = todos
		self.include_completed_calls = []

	def get_todos(self, include_completed=False):
		self.include_completed_calls.append(include_completed)
		if include_completed:
			return list(self._todos)
		return [t for t in self._todos if 'STATUS:COMPLETED' not in t.data]

	def todos(self, *args, **kwargs):
		return self.get_todos(*args, **kwargs)


class _FakePrincipal:
	def __init__(self, calendars):
		self._calendars = calendars

	def calendars(self):
		return self._calendars


class _FakeCal:
	def __init__(self, calendars):
		self._principal = _FakePrincipal(calendars)

	def principal(self):
		return self._principal


class _FakeNcImpl:
	def __init__(self, calendars):
		self.cal = _FakeCal(calendars)

	def set_user(self, user):
		pass

	@property
	def user(self):
		async def _u():
			return 'tasks-test'

		return _u()

	def ocs(self, method, path):
		return {
			'email': 'tasks-test@example.com',
			'displayname': 'Tasks Test',
			'timezone': 'Europe/Berlin',
		}


def _sync_fns():
	cal_obj = _FakeCalendar([
		_FakeTodo(_vtodo('pending-1', 'NEEDS-ACTION')),
		_FakeTodo(_vtodo('done-1', 'COMPLETED')),
	])
	nc_clients.NextcloudApp = lambda: _FakeNcImpl([cal_obj])
	tools = asyncio.run(cal.get_tools(_FakeNcImpl([cal_obj])))
	by_name = {t.name: t for t in tools}

	def inner(tool_name, fn_name):
		wrapper = getattr(by_name[tool_name], 'coroutine', None) or by_name[tool_name].func
		return inspect.getclosurevars(wrapper).nonlocals[fn_name]

	fns = {
		'list_tasks_sync': inner('list_tasks', 'list_tasks_sync'),
		'complete_task_sync': inner('complete_task', 'complete_task_sync'),
		'update_task_sync': inner('update_task', 'update_task_sync'),
		'delete_task_sync': inner('delete_task', 'delete_task_sync'),
	}
	fns['list_tasks'] = getattr(by_name['list_tasks'], 'coroutine', None) or by_name['list_tasks'].func
	return cal_obj, fns


def test_list_tasks_defaults_to_pending():
	cal_obj, fns = _sync_fns()
	tasks = fns['list_tasks_sync']()
	assert [t['uid'] for t in tasks] == ['pending-1']
	assert cal_obj.include_completed_calls == [False]


def test_list_tasks_can_include_completed():
	cal_obj, fns = _sync_fns()
	tasks = fns['list_tasks_sync'](include_completed=True)
	assert {t['uid'] for t in tasks} == {'pending-1', 'done-1'}
	assert cal_obj.include_completed_calls == [True]


def test_list_tasks_tool_fetches_completed_when_filtering():
	cal_obj, fns = _sync_fns()
	list_tasks = fns['list_tasks']
	tasks = asyncio.run(list_tasks(filter_status='COMPLETED'))
	assert [t['uid'] for t in tasks] == ['done-1']
	assert cal_obj.include_completed_calls == [True]


def test_complete_task_finds_completed_todo():
	cal_obj, fns = _sync_fns()
	done = cal_obj._todos[1]
	original_data = done.data
	assert fns['complete_task_sync']('Personal', 'done-1') is True
	assert cal_obj.include_completed_calls == [True]
	# An already-completed task is a no-op: its completion timestamp is kept.
	assert done.saved == 0
	assert done.data == original_data


def test_complete_task_marks_pending_todo():
	cal_obj, fns = _sync_fns()
	pending = cal_obj._todos[0]
	assert fns['complete_task_sync']('Personal', 'pending-1') is True
	assert pending.saved == 1
	assert 'STATUS:COMPLETED' in pending.data
	assert 'COMPLETED:' in pending.data


def test_update_task_finds_completed_todo():
	cal_obj, fns = _sync_fns()
	assert fns['update_task_sync']('Personal', 'done-1', title='renamed') is True
	assert cal_obj.include_completed_calls == [True]
	done = [t for t in cal_obj._todos if 'done-1' in t.data][0]
	assert done.saved == 1


def test_delete_task_finds_completed_todo():
	cal_obj, fns = _sync_fns()
	assert fns['delete_task_sync']('Personal', 'done-1') is True
	assert cal_obj.include_completed_calls == [True]
	done = cal_obj._todos[1]
	assert done.deleted is True


if __name__ == '__main__':
	failures = 0
	for name, fn in sorted(list(globals().items())):
		if name.startswith('test_') and callable(fn):
			try:
				fn()
				print(f'ok {name}')
			except Exception as e:  # noqa: BLE001
				failures += 1
				print(f'FAIL {name}: {e!r}')
	sys.exit(1 if failures else 0)
