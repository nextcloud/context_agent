# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation labels of the calendar task tools: named by what the calendar holds under the uid.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_task_label.py

or via pytest when available. The CalDAV client is stubbed with a fake.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

TASK_TOOLS = ('complete_task', 'update_task', 'delete_task')


def _todo(uid, title):
	return SimpleNamespace(data='\r\n'.join([
		'BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//test//test//EN',
		'BEGIN:VTODO', f'UID:{uid}', 'DTSTAMP:20260101T000000Z', *([f'SUMMARY:{title}'] if title else []), 'END:VTODO',
		'END:VCALENDAR', '',
	]))


CALENDARS = [
	SimpleNamespace(name='Personal', todos=lambda: [
		SimpleNamespace(data='not a calendar'), _todo('uid-1', 'Buy milk'), _todo('uid-2', 'Call Alice'), _todo('uid-3', None),
	]),
	SimpleNamespace(name='Work', todos=lambda: [_todo('uid-4', 'Write report')]),
]


class _FakeNc:
	@property
	def user(self):
		async def _user():
			return 'task-label-test'

		return _user()


def _label(tool_name, **args):
	client = SimpleNamespace(cal=SimpleNamespace(principal=lambda: SimpleNamespace(calendars=lambda: CALENDARS)))

	async def fake_sync_client(nc):
		return client

	async def run():
		with mock.patch.object(calendar, 'sync_client', fake_sync_client):
			tools = {t.name: t for t in await calendar.get_tools(_FakeNc())}
		return await describe_tool_call(tools[tool_name], args)

	return asyncio.run(run())


def test_task_tools_name_the_task_by_its_current_title():
	for name in TASK_TOOLS:
		label = _label(name, calendar_name='Personal', task_uid='uid-2', title='Something else')
		assert label == {'task': 'Call Alice'}, (name, label)


def test_a_task_is_only_named_in_the_calendar_the_call_acts_on():
	for name in TASK_TOOLS:
		assert _label(name, calendar_name='Personal', task_uid='uid-4') is None, name
		assert _label(name, calendar_name='Work', task_uid='uid-4') == {'task': 'Write report'}, name


def test_unknown_or_untitled_tasks_give_no_label():
	assert _label('delete_task', calendar_name='Personal', task_uid='uid-9') is None
	assert _label('delete_task', calendar_name='Nowhere', task_uid='uid-1') is None
	assert _label('delete_task', calendar_name='Personal', task_uid='uid-3') is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
