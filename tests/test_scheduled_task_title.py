# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Titles in list_scheduled_tasks and update_scheduled_task.

The title of a Scheduled Task is stored on its chat session in the Assistant app.
The network layer is stubbed with a fake.
"""
import asyncio
import os
import sys

import pytest
from nc_py_api import NextcloudException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import assignments  # noqa: E402

ASSIGNMENTS = '/ocs/v2.php/apps/assistant/assignments'
SESSIONS = '/ocs/v2.php/apps/assistant/chat/sessions'


class _FakeAsyncNc:
	def __init__(self, assignments, sessions):
		self.assignments = assignments
		self.sessions = sessions
		self.calls = []
		self.patch_error = None
		self.sessions_error = None

	async def ocs(self, method, path, json=None, params=None, response_type=None):
		self.calls.append((method, path, json, params, response_type))
		if method == 'GET' and path == ASSIGNMENTS:
			return {'assignments': [dict(a) for a in self.assignments]}
		if method == 'GET' and path == SESSIONS:
			if self.sessions_error is not None:
				raise self.sessions_error
			return self.sessions
		if method == 'PATCH':
			if self.patch_error is not None:
				raise self.patch_error
			return {'assignment': {'id': int(path.rsplit('/', 1)[1])}}
		return True


def _tool(nc, name):
	tools = {t.name: t for t in asyncio.run(assignments.get_tools(nc))}
	return tools[name].coroutine


def _nc():
	return _FakeAsyncNc(
		assignments=[{'id': 1, 'prompt': 'Do X'}, {'id': 2, 'prompt': 'Do Y'}],
		sessions=[{'id': 11, 'assignment_id': 1, 'title': 'Daily triage'}],
	)


def test_list_adds_titles_from_assignment_sessions():
	nc = _nc()
	result = asyncio.run(_tool(nc, 'list_scheduled_tasks')())
	assert [(a['id'], a['title']) for a in result['assignments']] == [(1, 'Daily triage'), (2, None)]
	assert ('GET', SESSIONS, None, {'isAssignment': 'true'}, 'json') in nc.calls


def test_list_without_titles_when_sessions_fail():
	nc = _nc()
	nc.sessions_error = NextcloudException(500, 'Failed to get chat sessions')
	result = asyncio.run(_tool(nc, 'list_scheduled_tasks')())
	assert [(a['id'], a['title']) for a in result['assignments']] == [(1, None), (2, None)]


def test_update_title_renames_the_session():
	nc = _nc()
	result = asyncio.run(_tool(nc, 'update_scheduled_task')(id=1, title='  Weekly triage '))
	assert result == {'assignment': {'id': 1, 'title': 'Weekly triage'}}
	assert nc.calls[-1] == ('PUT', f'{SESSIONS}/11', {'title': 'Weekly triage'}, None, 'json')


def test_update_title_is_not_changed_when_patch_fails():
	nc = _nc()
	nc.patch_error = RuntimeError('invalid recurrence rule')
	with pytest.raises(RuntimeError):
		asyncio.run(_tool(nc, 'update_scheduled_task')(id=1, title='New', recurrence_rule='FREQ=NEVER'))
	assert not any(c[0] == 'PUT' for c in nc.calls)


def test_update_too_long_title_raises_before_any_change():
	nc = _nc()
	update = _tool(nc, 'update_scheduled_task')
	with pytest.raises(ValueError):
		asyncio.run(update(id=1, title='x' * (assignments.MAX_TITLE_LENGTH + 1), prompt='Do Z'))
	assert nc.calls == []
	# the limit itself is allowed
	asyncio.run(update(id=1, title='x' * assignments.MAX_TITLE_LENGTH))
	assert nc.calls[-1][0] == 'PUT'


def test_update_without_title_does_not_touch_sessions():
	nc = _nc()
	asyncio.run(_tool(nc, 'update_scheduled_task')(id=1, prompt='Do Z'))
	assert [c[:2] for c in nc.calls] == [('PATCH', f'{ASSIGNMENTS}/1')]


def test_update_empty_title_raises_before_any_change():
	nc = _nc()
	with pytest.raises(ValueError):
		asyncio.run(_tool(nc, 'update_scheduled_task')(id=1, title='  ', prompt='Do Z'))
	assert nc.calls == []


def test_update_title_without_session_raises_before_any_change():
	nc = _nc()
	with pytest.raises(ValueError):
		asyncio.run(_tool(nc, 'update_scheduled_task')(id=2, title='New', prompt='Do Z'))
	assert all(c[0] == 'GET' for c in nc.calls)
