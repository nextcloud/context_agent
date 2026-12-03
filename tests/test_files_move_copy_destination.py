# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""move_file and copy_file: the Destination header for paths outside ASCII or with special characters.

Run standalone:

	PYTHONPATH=. python tests/test_files_move_copy_destination.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from urllib.parse import unquote

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import files  # noqa: E402

ENDPOINT = 'http://nc.test'


class _FakeResponse:
	status_code = 201

	def raise_for_status(self):
		pass


class _FakeDavAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, **kwargs):
		# build the request the way the real adapter does, so headers httpx cannot send fail here too
		httpx.Request(method, url, headers=headers)
		self._nc.requests.append({'method': method, 'url': url, 'headers': headers})
		return _FakeResponse()


class _FakeAsyncNc:
	def __init__(self, user_id='alice'):
		self._user_id = user_id
		self.requests = []
		self.app_cfg = SimpleNamespace(endpoint=ENDPOINT)
		self._session = SimpleNamespace(adapter_dav=_FakeDavAdapter(self))

	async def ocs(self, method, path, json=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'id': self._user_id}
		raise AssertionError(f"unexpected OCS call {method} {path}")


def _destination(tool_name, destination_path, user_id='alice'):
	nc = _FakeAsyncNc(user_id)
	tools = {t.name: t for t in asyncio.run(files.get_tools(nc))}
	asyncio.run(tools[tool_name].coroutine(source_path='notes.txt', destination_path=destination_path))
	request, = nc.requests
	return request['headers']['Destination']


def _decoded_path(destination, user_id='alice'):
	# what the DAV server reads from the header
	prefix = f"{ENDPOINT}/remote.php/dav/files/{user_id}/"
	assert destination.startswith(prefix), destination
	return unquote(destination[len(prefix):])


def test_chinese_destination_is_percent_encoded_utf8():
	for tool_name in ('move_file', 'copy_file'):
		destination = _destination(tool_name, '中文目录/笔记.txt')
		assert destination == (
			f"{ENDPOINT}/remote.php/dav/files/alice/"
			'%E4%B8%AD%E6%96%87%E7%9B%AE%E5%BD%95/%E7%AC%94%E8%AE%B0.txt'
		), destination


def test_non_ascii_and_special_characters_survive_the_round_trip():
	for path in ('Документи/звіт 2026.txt', 'Café/résumé.txt', 'a b/100% done #1?.txt', 'x/%2e%2e/y.txt'):
		for tool_name in ('move_file', 'copy_file'):
			destination = _destination(tool_name, path)
			destination.encode('ascii')
			assert _decoded_path(destination) == path, (tool_name, path, destination)


def test_slashes_stay_separators_and_a_leading_slash_is_dropped():
	destination = _destination('move_file', '/Documents/中文/file.txt')
	assert destination == f"{ENDPOINT}/remote.php/dav/files/alice/Documents/%E4%B8%AD%E6%96%87/file.txt", destination


def test_user_id_is_encoded_too():
	destination = _destination('copy_file', 'a.txt', user_id='jürgen müller')
	assert destination == f"{ENDPOINT}/remote.php/dav/files/j%C3%BCrgen%20m%C3%BCller/a.txt", destination


def test_ascii_destination_is_unchanged():
	assert _destination('move_file', 'Documents/report.txt') == (
		f"{ENDPOINT}/remote.php/dav/files/alice/Documents/report.txt"
	)


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
