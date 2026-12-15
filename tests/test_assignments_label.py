# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Scheduled Task tools: named by the title the assistant holds for the id.

Run standalone:

	PYTHONPATH=. python tests/test_assignments_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import assignments  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

SESSIONS = [
	{'id': 3, 'title': 'Transcribe audio files', 'assignment_id': 7},
	{'id': 4, 'title': 'Weekly report', 'assignment_id': 8},
	{'id': 5, 'title': None, 'assignment_id': 9},
	{'id': 6, 'title': '', 'assignment_id': 10},
]


class _FakeAsyncNc:
	async def ocs(self, method, path, json=None, params=None, response_type=None):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		assert path == '/ocs/v2.php/apps/assistant/chat/sessions', path
		assert params == {'isAssignment': 'true'}, params
		assert response_type == 'json', response_type
		return SESSIONS


def _label(tool_name, **args):
	tools = {t.name: t for t in asyncio.run(assignments.get_tools(_FakeAsyncNc()))}
	return asyncio.run(describe_tool_call(tools[tool_name], args))


def test_update_and_delete_name_the_task_by_its_stored_title():
	for name in ('update_scheduled_task', 'delete_scheduled_task'):
		label = _label(name, id=8, prompt='Transcribe audio files')
		assert label == {'scheduled_task': 'Weekly report'}, (name, label)
		assert list(label) == ['scheduled_task'], (name, label)


def test_unknown_task_gives_no_label():
	assert _label('delete_scheduled_task', id=99) is None


def test_task_without_a_title_gives_no_label():
	assert _label('delete_scheduled_task', id=9) is None
	assert _label('delete_scheduled_task', id=10) is None


def test_create_gives_no_label():
	assert _label('create_scheduled_task', title='Weekly report', prompt='Do X', recurrence_rule='') is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
