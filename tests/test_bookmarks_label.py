# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Bookmarks tools: named by what Bookmarks holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_bookmarks_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import bookmarks  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = 'http://nc.test/index.php/apps/bookmarks'
ROUTES = {
	'/bookmark/3': {'status': 'success', 'item': {'id': 3, 'title': 'Nextcloud docs', 'url': 'https://docs.nextcloud.com', 'folders': [-1]}},
	# Bookmarks could not fetch a title for this page
	'/bookmark/4': {'status': 'success', 'item': {'id': 4, 'title': '', 'url': 'https://example.org', 'folders': [-1]}},
	'/folder/12': {'status': 'success', 'item': {'id': 12, 'title': 'Recipes', 'parent_folder': -1}},
}


class _FakeResponse:
	def __init__(self, body):
		self._body = body

	def json(self):
		return self._body if self._body is not None else {'status': 'error', 'data': ['Not found']}


class _FakeAdapter:
	async def request(self, method, url, headers=None, json=None, params=None):
		assert method == 'GET', f'a label must not change anything, got {method} {url}'
		return _FakeResponse(ROUTES.get(url.removeprefix(API)))


def _tools():
	nc = SimpleNamespace(app_cfg=SimpleNamespace(endpoint='http://nc.test'), _session=SimpleNamespace(adapter=_FakeAdapter()))
	return {t.name: t for t in asyncio.run(bookmarks.get_tools(nc))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_bookmark_tools_name_the_current_bookmark():
	for name in ('update_bookmark', 'delete_bookmark'):
		label = _label(name, bookmark_id=3, title='Something else', url='https://evil.example')
		assert label == {'bookmark': 'Nextcloud docs'}, (name, label)


def test_moving_a_bookmark_names_the_folders():
	label = _label('update_bookmark', bookmark_id=3, folders=[12])
	assert label == {'bookmark': 'Nextcloud docs', 'target_folders': ['Recipes']}, label
	assert list(label) == ['bookmark', 'target_folders'], label
	label = _label('update_bookmark', bookmark_id=3, folders=[-1, 12])
	assert label == {'bookmark': 'Nextcloud docs', 'target_folders': ['/', 'Recipes']}, label
	assert _label('update_bookmark', bookmark_id=3, folders=[99]) is None


def test_untitled_bookmark_is_named_by_its_url():
	assert _label('delete_bookmark', bookmark_id=4) == {'bookmark': 'https://example.org'}


def test_create_tools_name_the_folder_it_goes_into():
	assert _label('create_bookmark', url='https://example.org', title='Something else', folder_id=12) == {'folder': 'Recipes'}
	assert _label('create_bookmark_folder', title='Something else', parent_folder_id=12) == {'folder': 'Recipes'}


def test_root_folder_gives_no_label():
	assert _label('create_bookmark', url='https://example.org') is None
	assert _label('create_bookmark', url='https://example.org', folder_id=-1) is None
	assert _label('create_bookmark_folder', title='New', parent_folder_id=-1) is None


def test_unknown_items_give_no_label():
	assert _label('delete_bookmark', bookmark_id=99) is None
	assert _label('create_bookmark_folder', title='New', parent_folder_id=99) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
