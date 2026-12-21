# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""add_tags and remove_tags against Nextcloud's systemtags DAV endpoints.

Run standalone:

    PYTHONPATH=. python tests/test_files_tags.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import files  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	CallClassification,
	ConfirmationPolicy,
	ImpulseRadius,
	Reversibility,
	classify_destructive,
	classify_item_count,
	classify_reversibility,
	classify_tool_call,
	describe_tool_call,
	get_impulse_hook,
)

ENDPOINT = 'http://nc.test'
DAV = '/remote.php/dav'
FILES = {
	'/Docs/report.txt': 101,
	'/Docs/notes.txt': 202,
	'/Docs/tricky #?.txt': 303,
}
TAGS = {'1': 'Finance', '2': 'Urgent'}


def _multistatus(entries):
	"""Build a DAV multistatus response for the (href, id, name) entries given."""
	responses = [
		'<d:response><d:href>{}</d:href><d:propstat><d:prop>'
		'<oc:id/><oc:display-name/>'
		'</d:prop><d:status>HTTP/1.1 404 Not Found</d:status></d:propstat></d:response>'.format(DAV + '/systemtags/')
	]
	for href, tag_id, name in entries:
		responses.append(
			f'<d:response><d:href>{href}</d:href><d:propstat><d:prop>'
			f'<oc:id>{tag_id}</oc:id><oc:display-name>{name}</oc:display-name>'
			'</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
		)
	xml = (
		'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
		+ ''.join(responses)
		+ '</d:multistatus>'
	)
	return xml


class _FakeResponse:
	def __init__(self, status_code=200, text='', headers=None):
		self.status_code = status_code
		self.text = text
		self.headers = headers or {}

	def raise_for_status(self):
		if self.status_code >= 400:
			raise RuntimeError(f'HTTP {self.status_code}')


class _FakeDavAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, data=None, json=None):
		path = unquote(urlsplit(url).path)
		self._nc.requests.append({
			'method': method,
			'path': path,
			'headers': headers or {},
			'data': data,
			'json': json,
		})
		return self._nc.handle(method, path, data, json)


class _FakeAsyncNc:
	def __init__(self, files=None, tags=None, relations=None, mount_types=None, shares=None):
		self.files = FILES if files is None else files
		self.tags = dict(TAGS if tags is None else tags)
		self.relations = {file_id: set(tag_ids) for file_id, tag_ids in (relations or {}).items()}
		self.mount_types = mount_types or {}
		self.shares = shares or []
		self.requests = []
		self._next_tag_id = max((int(tag_id) for tag_id in self.tags), default=0) + 1
		self.app_cfg = SimpleNamespace(endpoint=ENDPOINT)
		self._session = SimpleNamespace(adapter_dav=_FakeDavAdapter(self))

	@property
	def user(self):
		async def _u():
			return 'alice'

		return _u()

	async def ocs(self, method, path, params=None, **_kwargs):
		assert method == 'GET' and path == '/ocs/v2.php/apps/files_sharing/api/v1/shares', (method, path)
		return self.shares

	def handle(self, method, path, data, json):
		if method == 'PROPFIND' and path.startswith(f'{DAV}/files/alice/'):
			if data and 'mount-type' in data:
				mount_type = self.mount_types.get(path[len(f'{DAV}/files/alice/'):], '')
				return _FakeResponse(207, (
					'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">'
					'<d:response><d:propstat><d:prop><nc:mount-type>'
					f'{mount_type}'
					'</nc:mount-type></d:prop></d:propstat></d:response></d:multistatus>'
				))
			file_path = '/' + path[len(f'{DAV}/files/alice/'):]
			if file_path not in self.files:
				return _FakeResponse(404)
			file_id = self.files[file_path]
			return _FakeResponse(207, (
				'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
				f'<d:response><d:propstat><d:prop><oc:fileid>{file_id}</oc:fileid></d:prop></d:propstat></d:response>'
				'</d:multistatus>'
			))
		if method == 'PROPFIND' and path == f'{DAV}/systemtags/':
			return _FakeResponse(207, _multistatus([
				(f'{DAV}/systemtags/{tag_id}', tag_id, name)
				for tag_id, name in sorted(self.tags.items(), key=lambda item: int(item[0]))
			]))
		if method == 'POST' and path == f'{DAV}/systemtags/':
			self._create_tag(json)
			return _FakeResponse(201, headers={'Content-Location': f'{DAV}/systemtags/{self._last_created}'})
		if path.startswith(f'{DAV}/systemtags-relations/files/'):
			parts = path[len(f'{DAV}/systemtags-relations/files/'):].split('/')
			file_id = int(parts[0])
			if len(parts) == 1 and method == 'PROPFIND':
				if file_id not in self.files.values():
					return _FakeResponse(404)
				entries = [
					(f'{DAV}/systemtags-relations/files/{file_id}/{tag_id}', tag_id, self.tags[tag_id])
					for tag_id in sorted(self.relations.get(file_id, ()), key=int)
				]
				return _FakeResponse(207, _multistatus(entries))
			tag_id = parts[1]
			if method == 'PUT':
				if tag_id in self.relations.setdefault(file_id, set()):
					return _FakeResponse(409)
				self.relations[file_id].add(tag_id)
				return _FakeResponse(201)
			if method == 'DELETE':
				self.relations.setdefault(file_id, set()).discard(tag_id)
				return _FakeResponse(204)
		raise AssertionError(f'unexpected DAV request {method} {path}')

	def _create_tag(self, json):
		assert json['userVisible'] is True and json['userAssignable'] is True, json
		name = json['name']
		if any(existing.casefold() == name.casefold() for existing in self.tags.values()):
			raise AssertionError(f'tag {name} already exists')
		tag_id = str(self._next_tag_id)
		self._next_tag_id += 1
		self.tags[tag_id] = name
		self._last_created = tag_id


def _tools(nc):
	return {t.name: t for t in asyncio.run(files.get_tools(nc))}


def _call(nc, tool_name, **kwargs):
	return asyncio.run(_tools(nc)[tool_name].coroutine(**kwargs))


def _requests(nc, method):
	return [request for request in nc.requests if request['method'] == method]


def test_add_tags_reuses_existing_tags_case_insensitively_for_multiple_files():
	nc = _FakeAsyncNc()
	result = _call(nc, 'add_tags', file_paths=['/Docs/report.txt', '/Docs/notes.txt'], tags=['finance'])
	assert result == {'status': 'success', 'paths': ['/Docs/report.txt', '/Docs/notes.txt'], 'tags': ['Finance']}
	assert not _requests(nc, 'POST'), 'an existing tag was created again'
	assert nc.relations[101] == {'1'} and nc.relations[202] == {'1'}, nc.relations


def test_add_tags_creates_a_missing_tag_once_and_assigns_it_to_every_file():
	nc = _FakeAsyncNc()
	result = _call(nc, 'add_tags', file_paths=['Docs/notes.txt'], tags=['newtag'])
	assert result['tags'] == ['newtag']
	[post] = _requests(nc, 'POST')
	assert post['headers']['Content-Type'] == 'application/json', post
	assert post['json'] == {'name': 'newtag', 'userVisible': True, 'userAssignable': True}, post
	new_tag_id = max(nc.tags, key=int)
	assert nc.tags[new_tag_id] == 'newtag'
	assert nc.relations[202] == {new_tag_id}, nc.relations


def test_add_tags_does_not_reassign_a_tag_already_on_the_file():
	nc = _FakeAsyncNc(relations={101: {'1'}, 202: set()})
	_call(nc, 'add_tags', file_paths=['/Docs/report.txt', '/Docs/notes.txt'], tags=['Finance'])
	assert _requests(nc, 'PUT') == [{
		'method': 'PUT', 'path': f'{DAV}/systemtags-relations/files/202/1',
		'headers': {}, 'data': None, 'json': None,
	}]


def test_remove_tags_removes_only_tags_the_files_have_case_insensitively():
	nc = _FakeAsyncNc(relations={101: {'1', '2'}, 202: {'1'}})
	result = _call(nc, 'remove_tags', file_paths=['/Docs/report.txt', '/Docs/notes.txt'], tags=['FINANCE'])
	assert result == {'status': 'success', 'paths': ['/Docs/report.txt', '/Docs/notes.txt'], 'tags': ['Finance']}
	assert nc.relations[101] == {'2'}, nc.relations
	assert nc.relations[202] == set(), nc.relations


def test_remove_tags_leaves_an_unassigned_tag_alone():
	nc = _FakeAsyncNc(relations={101: set(), 202: {'1'}})
	_call(nc, 'remove_tags', file_paths=['/Docs/report.txt', '/Docs/notes.txt'], tags=['Finance'])
	assert _requests(nc, 'DELETE') == [{
		'method': 'DELETE', 'path': f'{DAV}/systemtags-relations/files/202/1',
		'headers': {}, 'data': None, 'json': None,
	}]


def test_remove_tags_rejects_an_unknown_tag_before_changing_anything():
	nc = _FakeAsyncNc(relations={101: {'1'}})
	try:
		_call(nc, 'remove_tags', file_paths=['/Docs/report.txt'], tags=['Missing'])
	except ValueError as exc:
		assert 'Missing' in str(exc)
	else:
		raise AssertionError('an unknown tag was accepted')
	assert not _requests(nc, 'DELETE') and not _requests(nc, 'PUT')


def test_add_tags_rejects_a_missing_file_before_creating_or_tagging_anything():
	nc = _FakeAsyncNc()
	try:
		_call(nc, 'add_tags', file_paths=['/Docs/nope.txt'], tags=['Finance'])
	except Exception as exc:
		assert 'nope.txt' in str(exc)
	else:
		raise AssertionError('a missing file was accepted')
	assert not _requests(nc, 'POST') and not _requests(nc, 'PUT')


def test_paths_with_special_characters_are_resolved_and_tagged():
	nc = _FakeAsyncNc()
	_call(nc, 'add_tags', file_paths=['/Docs/tricky #?.txt'], tags=['Finance'])
	assert nc.relations[303] == {'1'}, nc.relations


def test_confirmation_labels_show_normalized_files_and_tags_as_lists():
	nc = _FakeAsyncNc()
	tools = _tools(nc)
	for tool_name in ('add_tags', 'remove_tags'):
		tool = tools[tool_name]
		labels = asyncio.run(describe_tool_call(tool, {
			'file_paths': ['/Docs/report.txt', '/Docs/notes.txt'],
			'tags': ['finance, urgent', 'urgent'],
		}))
		assert labels == {
			'file': ['/Docs/report.txt', '/Docs/notes.txt'],
			'tag': ['finance, urgent', 'urgent'],
		}, (tool_name, labels)
		# hooks see raw arguments before the tool validates them
		assert asyncio.run(describe_tool_call(tool, {
			'file_paths': '/Docs/report.txt',
			'tags': 'Finance',
		})) == {'file': ['/Docs/report.txt'], 'tag': ['Finance']}, tool_name


def test_empty_paths_and_tags_are_rejected():
	nc = _FakeAsyncNc()
	for kwargs in (
		{'file_paths': [], 'tags': ['Finance']},
		{'file_paths': ['/Docs/report.txt'], 'tags': []},
		{'file_paths': ['/Docs/report.txt'], 'tags': ['  ']},
		{'file_paths': ['/Docs/../report.txt'], 'tags': ['Finance']},
	):
		try:
			_call(nc, 'add_tags', **kwargs)
		except ValueError:
			pass
		else:
			raise AssertionError(f'invalid arguments accepted: {kwargs}')
	assert not nc.requests, 'validation must not issue requests'


def test_classification_matches_editing_a_file_and_confirms_by_default():
	nc = _FakeAsyncNc(mount_types={'Docs/report.txt': 'group'})
	tools = _tools(nc)
	for tool_name in ('add_tags', 'remove_tags'):
		tool = tools[tool_name]
		args = {'file_paths': ['/Docs/report.txt', '/Docs/notes.txt'], 'tags': 'Finance'}
		radius = asyncio.run(get_impulse_hook(tool)(file_paths=args['file_paths']))
		assert radius == ImpulseRadius.GROUP, (tool_name, radius)
		private_radius = asyncio.run(classify_tool_call(tool, {'file_paths': '/Docs/private.txt', 'tags': 'Finance'}))
		assert private_radius == ImpulseRadius.SELF
		assert asyncio.run(classify_destructive(tool, args)) is True
		assert asyncio.run(classify_reversibility(tool, args)) == Reversibility.REVERSIBLE
		assert asyncio.run(classify_item_count(tool, args, 11)) == 2
		assert asyncio.run(classify_item_count(tool, {'file_paths': ['a', 'a', 'b'], 'tags': 'x'}, 11)) == 2
		assert asyncio.run(classify_item_count(tool, {'file_paths': ['a', 'b'], 'tags': 'x'}, 1)) == 1
		private_args = {'file_paths': '/Docs/private.txt', 'tags': 'Finance'}
		classification = CallClassification(
			asyncio.run(classify_tool_call(tool, private_args)),
			asyncio.run(classify_destructive(tool, private_args)),
			asyncio.run(classify_reversibility(tool, private_args)),
			asyncio.run(classify_item_count(tool, private_args, 11)),
		)
		assert classification.radius == ImpulseRadius.SELF, classification
		assert ConfirmationPolicy().needs_confirmation([classification]), tool_name


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
