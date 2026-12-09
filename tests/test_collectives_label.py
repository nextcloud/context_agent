# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation labels of the Collectives tools: named by what Collectives holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_collectives_label.py

or via pytest when available. The OCS layer is stubbed with a fake.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import collectives  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = '/ocs/v2.php/apps/collectives/api/v1.0'
ROUTES = {
	'/collectives': {'collectives': [{'id': 1, 'name': 'Handbook'}, {'id': 2, 'name': 'Other'}]},
	'/collectives/1/pages': {'pages': [
		{'id': 10, 'title': 'Handbook', 'parentId': 0},
		{'id': 11, 'title': 'Onboarding', 'parentId': 10},
		{'id': 12, 'title': 'Holidays', 'parentId': 11},
	]},
	'/collectives/2/pages': {'pages': [{'id': 20, 'title': 'Other', 'parentId': 0}]},
	'/collectives/1/pages/trash': {'pages': [{'id': 13, 'title': 'Old policy', 'parentId': 11}]},
}


class _FakeNc:
	app_cfg = SimpleNamespace(endpoint='http://nc.test')

	async def ocs(self, method, path, json=None):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		body = ROUTES.get(path.removeprefix(API))
		if body is None:
			raise RuntimeError(f'404 {path}')
		return body


def _label(tool_name, **args):
	tools = {t.name: t for t in asyncio.run(collectives.get_tools(_FakeNc()))}
	return asyncio.run(describe_tool_call(tools[tool_name], args))


def test_trash_collective_names_the_collective():
	assert _label('trash_collective', collective_id=1) == {'collective': 'Handbook'}


def test_page_tools_name_the_current_page():
	for name in ('update_page_content', 'rename_page', 'set_page_emoji', 'trash_page'):
		label = _label(name, collective_id=1, page_id=12, title='Something else', content='x', emoji='📝')
		assert label == {'page': 'Holidays', 'collective': 'Handbook'}, (name, label)
		# most specific first
		assert list(label) == ['page', 'collective'], (name, label)


def test_create_page_names_the_parent():
	assert _label('create_page', collective_id=1, parent_id=11, title='New') == {'parent_page': 'Onboarding', 'collective': 'Handbook'}


def test_landing_page_is_named_by_its_own_title():
	assert _label('create_page', collective_id=1, parent_id=10, title='New') == {'parent_page': 'Handbook', 'collective': 'Handbook'}
	assert _label('rename_page', collective_id=1, page_id=10, title='New') == {'page': 'Handbook', 'collective': 'Handbook'}


def test_move_page_names_page_and_new_parent():
	# moving under the landing page names it like any other parent
	label = _label('move_page', collective_id=1, page_id=12, parent_id=10)
	assert label == {'page': 'Holidays', 'collective': 'Handbook', 'target_page': 'Handbook'}, label
	label = _label('move_page', collective_id=1, page_id=11, parent_id=12)
	assert label == {'page': 'Onboarding', 'collective': 'Handbook', 'target_page': 'Holidays'}, label


def test_trashed_page_tools_look_in_the_trash():
	for name in ('restore_page', 'delete_page_permanently'):
		assert _label(name, collective_id=1, page_id=13) == {'page': 'Old policy', 'collective': 'Handbook'}, name
		assert _label(name, collective_id=1, page_id=12) is None, name


def test_page_of_another_collective_gives_no_label():
	assert _label('trash_page', collective_id=1, page_id=20) is None
	assert _label('move_page', collective_id=1, page_id=12, parent_id=20) is None


def test_unknown_collective_gives_no_label():
	assert _label('trash_collective', collective_id=9) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
