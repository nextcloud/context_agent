# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The memory tools: a write or deletion that Nextcloud refused is not reported as a success.

Run standalone:

	PYTHONPATH=. python tests/test_memory_errors.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import memory  # noqa: E402

CALLS = (
	('store_memory', 'PUT', {'path': '/note.md', 'content': 'text'}),
	('delete_memory', 'DELETE', {'path': '/note.md'}),
	('delete_memory_folder', 'DELETE', {'path': '/work'}),
)


class _FakeDavAdapter:
	def __init__(self, statuses):
		self._statuses = statuses

	async def request(self, method, url, **kwargs):
		return httpx.Response(self._statuses[method], request=httpx.Request(method, url))


class _FakeAsyncNc:
	def __init__(self, statuses):
		self.app_cfg = SimpleNamespace(endpoint='http://nc.test')
		self._session = SimpleNamespace(adapter_dav=_FakeDavAdapter(statuses))

	@property
	async def user(self):
		return 'alice'

	async def ocs(self, method, path, **kwargs):
		if path == '/ocs/v2.php/apps/assistant/api/v1/assistant-folder-path':
			return {'ocs': {'data': {'path': '/alice/files/Assistant'}}}
		if path == '/ocs/v2.php/taskprocessing/tasktypes':
			return {'types': {}}
		raise AssertionError(f"unexpected OCS call {method} {path}")


def _call(tool_name, method, status, args):
	nc = _FakeAsyncNc({'PROPFIND': 207, method: status})
	tools = {t.name: t for t in asyncio.run(memory.get_tools(nc))}
	return asyncio.run(tools[tool_name].coroutine(**args))


def test_a_refused_request_is_an_error():
	for tool_name, method, args in CALLS:
		for status in (403, 404, 423, 507):
			try:
				result = _call(tool_name, method, status, args)
			except httpx.HTTPStatusError as e:
				assert str(status) in str(e), (tool_name, status, e)
			else:
				raise AssertionError(f'{tool_name} returned {result} for HTTP {status}')


def test_an_accepted_request_is_a_success():
	for tool_name, method, args in CALLS:
		result = _call(tool_name, method, 204, args)
		assert result == {'status': 'success', 'path': args['path']}, (tool_name, result)


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
