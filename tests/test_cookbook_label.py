# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Cookbook tools: named by what Cookbook holds under the id.

Run standalone:

	PYTHONPATH=. python tests/test_cookbook_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import cookbook  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = 'http://nc.test/index.php/apps/cookbook/api/v1'
ROUTES = {
	'/recipes/8': {'id': 8, 'name': 'Apple pie', 'recipeCategory': 'Dessert'},
}


class _FakeResponse:
	def __init__(self, body):
		self._body = body

	def json(self):
		return self._body if self._body is not None else 'Recipe not found'


class _FakeAdapter:
	async def request(self, method, url, headers=None, json=None):
		assert method == 'GET', f'a label must not change anything, got {method} {url}'
		return _FakeResponse(ROUTES.get(url.removeprefix(API)))


def _tools():
	nc = SimpleNamespace(app_cfg=SimpleNamespace(endpoint='http://nc.test'), _session=SimpleNamespace(adapter=_FakeAdapter()))
	return {t.name: t for t in asyncio.run(cookbook.get_tools(nc))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_delete_recipe_names_the_recipe():
	label = _label('delete_recipe', recipe_id=8)
	assert label == {'recipe': 'Apple pie'}, label
	assert list(label) == ['recipe'], label


def test_unknown_recipe_gives_no_label():
	assert _label('delete_recipe', recipe_id=99) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
