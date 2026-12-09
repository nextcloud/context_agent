# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Tables tools: named by what Tables holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_tables_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import tables  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = 'http://nc.test/index.php/apps/tables/api/1'
ROUTES = {
	'/tables': [
		{'id': 1, 'title': 'Inventory', 'emoji': None},
		{'id': 2, 'title': 'Tasks', 'emoji': '📋'},
	],
	'/columns/7': {'id': 7, 'title': 'Price', 'tableId': 1},
	'/rows/42': {'id': 42, 'tableId': 2},
	# a column whose table the user cannot see
	'/columns/8': {'id': 8, 'title': 'Hidden', 'tableId': 99},
}


class _FakeResponse:
	reason_phrase = 'OK'

	def __init__(self, body):
		self._body = body
		self.status_code = 200 if body is not None else 404

	def json(self):
		return self._body if self._body is not None else {'message': 'not found'}


class _FakeAdapter:
	async def request(self, method, url, headers=None, json=None, params=None):
		assert method == 'GET', f'a label must not change anything, got {method} {url}'
		return _FakeResponse(ROUTES.get(url.removeprefix(API)))


def _tools():
	nc = SimpleNamespace(app_cfg=SimpleNamespace(endpoint='http://nc.test'), _session=SimpleNamespace(adapter=_FakeAdapter()))
	return {t.name: t for t in asyncio.run(tables.get_tools(nc))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_table_tools_name_the_current_table():
	for name in ('update_table', 'delete_table', 'create_row', 'create_column'):
		label = _label(name, table_id=1, title='Something else', data='{}', column_type='text')
		assert label == {'table': 'Inventory'}, (name, label)


def test_table_emoji_is_left_out():
	assert _label('delete_table', table_id=2) == {'table': 'Tasks'}


def test_column_tools_name_the_column_and_its_table():
	for name in ('update_column', 'delete_column'):
		label = _label(name, column_id=7, title='Something else')
		assert label == {'column': 'Price', 'table': 'Inventory'}, (name, label)
		# most specific first
		assert list(label) == ['column', 'table'], (name, label)


def test_row_tools_name_the_row_and_its_table():
	for name in ('update_row', 'delete_row'):
		label = _label(name, row_id=42, data='{}')
		assert label == {'row': '42', 'table': 'Tasks'}, (name, label)


def test_unknown_items_give_no_label():
	assert _label('delete_table', table_id=99) is None
	assert _label('delete_column', column_id=8) is None
	assert _label('delete_column', column_id=9) is None
	assert _label('delete_row', row_id=43) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
