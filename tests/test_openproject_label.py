# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of create_work_package: named by the project and assignee OpenProject holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_openproject_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import openproject  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = '/ocs/v2.php/apps/integration_openproject/api/v1'
ROUTES = {
	# integration_openproject keys the projects by id
	'/projects': {'3': {'id': 3, 'name': 'Website relaunch'}, '5': {'id': 5, 'name': 'Internal tools'}},
	'/projects/3/available-assignees': [{'id': 11, 'name': 'Alice Smith'}, {'id': 12, 'name': 'Bob Jones'}],
}


class _FakeAsyncNc:
	async def ocs(self, method, path, json=None, params=None, response_type=None):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		return ROUTES[path.removeprefix(API)]


def _label(**args):
	tools = {t.name: t for t in asyncio.run(openproject.get_tools(_FakeAsyncNc()))}
	return asyncio.run(describe_tool_call(tools['create_work_package'], args))


def test_names_the_project_not_the_title():
	label = _label(project_id=3, title='Fix the footer', description='In project "Other"', assignee_id=None)
	assert label == {'project': 'Website relaunch'}, label


def test_names_the_assignee_when_given():
	label = _label(project_id=3, title='Fix the footer', description=None, assignee_id=12)
	assert label == {'project': 'Website relaunch', 'assignee': 'Bob Jones'}, label
	assert list(label) == ['project', 'assignee'], label


def test_unknown_project_gives_no_label():
	assert _label(project_id=99, title='Fix the footer', description=None, assignee_id=None) is None


def test_assignee_not_available_in_the_project_gives_no_label():
	assert _label(project_id=3, title='Fix the footer', description=None, assignee_id=99) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
