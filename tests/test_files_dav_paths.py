# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The file tools send the whole path, also when a name holds `#`, `?`, `%` or non-ASCII characters.

Unescaped, httpx reads `#` as the start of a fragment and `?` as the start of a query,
so `report#old.txt` would reach the server as `report`.

Run standalone:

	PYTHONPATH=. python tests/test_files_dav_paths.py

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
from ex_app.lib.all_tools.lib.audience import mount_type_radius  # noqa: E402

ENDPOINT = 'http://nc.test'
PREFIX = '/remote.php/dav/files/alice/'
PATHS = ['Docs/report#old.txt', 'Docs/notes?v2.txt', 'Docs/100% done.txt', 'Документи/中文 #1?.txt']

FILEID_PROPFIND = (
	'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
	'<d:response><d:propstat><d:prop><oc:fileid>42</oc:fileid></d:prop></d:propstat></d:response>'
	'</d:multistatus>'
)
MOUNT_PROPFIND = (
	'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">'
	'<d:response><d:propstat><d:prop><nc:mount-type></nc:mount-type></d:prop></d:propstat></d:response>'
	'</d:multistatus>'
)


class _FakeResponse:
	def __init__(self, status_code=200, text=''):
		self.status_code = status_code
		self.text = text
		self.headers = {}

	def raise_for_status(self):
		pass


class _FakeStreamedResponse(_FakeResponse):
	encoding = 'UTF-8'

	async def iter_content(self, chunk_size):
		async def chunks():
			yield self.text.encode('utf-8')
		return chunks()

	async def close(self):
		pass


class _FakeDavAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, **kwargs):
		# what httpx really puts on the wire: the path, without anything it took for a query or fragment
		sent = httpx.Request(method, url, headers=headers)
		path = sent.url.raw_path.decode('ascii')
		assert '?' not in path, path
		destination = headers.get('Destination') if headers else None
		self._nc.sent.append((method, path, destination))
		if method == 'PROPFIND':
			return _FakeResponse(207, MOUNT_PROPFIND if 'mount-type' in kwargs.get('data', '') else FILEID_PROPFIND)
		if kwargs.get('stream'):
			return _FakeStreamedResponse(200, 'content')
		return _FakeResponse(201, 'content')


class _FakeAsyncNc:
	def __init__(self):
		self.sent = []
		self.app_cfg = SimpleNamespace(endpoint=ENDPOINT)
		self._session = SimpleNamespace(adapter_dav=_FakeDavAdapter(self))

	@property
	def user(self):
		async def _u():
			return 'alice'

		return _u()

	async def ocs(self, method, path, json=None, response_type=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'id': 'alice'}
		if path == '/ocs/v2.php/apps/files/api/v1/convert':
			return {'path': 'converted'}
		raise AssertionError(f"unexpected OCS call {method} {path}")


def _server_path(url_path):
	# what the DAV server reads: the path below the user's root, decoded once
	assert url_path.startswith(PREFIX), url_path
	return unquote(url_path[len(PREFIX):])


def _call(tool_name, **kwargs):
	nc = _FakeAsyncNc()
	tools = {t.name: t for t in asyncio.run(files.get_tools(nc))}
	asyncio.run(tools[tool_name].coroutine(**kwargs))
	return nc.sent


def test_single_path_tools_send_the_whole_path():
	for path in PATHS:
		for tool_name, kwargs in (
			('get_file_content', {'file_path': path}),
			('upload_file', {'path': path, 'content': 'x'}),
			('create_folder', {'path': path}),
			('delete_file', {'path': path}),
			('convert_file', {'source_path': path, 'target_mime_type': 'application/pdf'}),
		):
			(_method, url_path, _destination), = _call(tool_name, **kwargs)
			assert _server_path(url_path) == path, (tool_name, path, url_path)


def test_move_and_copy_send_the_whole_source_and_destination():
	for path in PATHS:
		for tool_name in ('move_file', 'copy_file'):
			(_method, url_path, destination), = _call(tool_name, source_path=path, destination_path=f'Archive/{path}')
			assert _server_path(url_path) == path, (tool_name, path, url_path)
			assert _server_path(destination[len(ENDPOINT):]) == f'Archive/{path}', (tool_name, destination)


def test_mount_lookup_asks_about_the_whole_path():
	nc = _FakeAsyncNc()
	asyncio.run(mount_type_radius(nc, 'Docs/report#old.txt'))
	asked = [_server_path(url_path) for _method, url_path, _destination in nc.sent]
	assert asked[0] == 'Docs/report#old.txt', asked


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
