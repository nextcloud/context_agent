# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The file reading tools return the text of PDF and office documents, not their bytes.

The Assistant app extracts the text, so reading a document creates no file.

Run standalone:

	PYTHONPATH=. python tests/test_files_parse_documents.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

from nc_py_api._exceptions import NextcloudException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import files  # noqa: E402
from ex_app.lib.all_tools.lib import files as files_lib  # noqa: E402

PDF = 'application/pdf'
DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
PARSE_FILE = '/ocs/v2.php/apps/assistant/api/v1/parse-file'


class _FakeResponse:
	"""A streamed response: the body is only read when text is awaited."""

	def __init__(self, nc, content_type, body):
		self._nc = nc
		self._body = body if isinstance(body, bytes) else body.encode('utf-8')
		self.status_code = 200
		self.headers = {'Content-Type': content_type, 'Content-Length': str(len(self._body))}
		self.encoding = 'UTF-8' if content_type.startswith('text/') else None
		self.closed = False

	def raise_for_status(self):
		if self._nc.http_error:
			raise self._nc.http_error

	async def iter_content(self, chunk_size):
		self._nc.calls.append(('DAV', 'body'))

		async def chunks():
			for start in range(0, len(self._body), chunk_size):
				self._nc.bytes_read = start + chunk_size
				yield self._body[start:start + chunk_size]
		return chunks()

	async def close(self):
		self.closed = True


class _FakeDavAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, **kwargs):
		self._nc.calls.append(('DAV', method))
		assert kwargs.get('stream'), 'the file is downloaded before its type and size are known'
		self._nc.response = _FakeResponse(self._nc, self._nc.content_type, self._nc.raw_body)
		if self._nc.content_length is not None:
			self._nc.response.headers['Content-Length'] = self._nc.content_length
		return self._nc.response


class _FakeAsyncNc:
	def __init__(self, content_type='text/plain', parsed='The minutes', parse_error=None, raw_body='raw body', content_length=None, http_error=None):
		self.calls = []
		self.content_type = content_type
		self.raw_body = raw_body
		self.content_length = content_length
		self.http_error = http_error
		self.bytes_read = 0
		self.response = None
		self.parsed = parsed
		self.parse_error = parse_error
		self.app_cfg = SimpleNamespace(endpoint='http://nc.test')
		self._session = SimpleNamespace(adapter_dav=_FakeDavAdapter(self))

	async def ocs(self, method, path, json=None, response_type=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'id': 'alice'}
		if path == PARSE_FILE:
			self.calls.append(('OCS', method, json))
			if self.parse_error:
				raise self.parse_error
			return {'parsedText': self.parsed}
		raise AssertionError(f"unexpected OCS call {method} {path}")


def _get_file_content(nc, file_path):
	tools = {t.name: t for t in asyncio.run(files.get_tools(nc))}
	return asyncio.run(tools['get_file_content'].coroutine(file_path=file_path))


def _node(mimetype, size):
	return SimpleNamespace(is_dir=False, info=SimpleNamespace(mimetype=mimetype, fileid=7, content_length=size))


def test_get_file_content_returns_the_text_of_a_pdf():
	nc = _FakeAsyncNc(content_type=PDF)
	assert _get_file_content(nc, '/Documents/minutes.pdf') == 'The minutes'
	assert ('OCS', 'POST', {'filePath': '/Documents/minutes.pdf'}) in nc.calls
	# the Assistant app reads the document on the server, so it is not downloaded
	assert ('DAV', 'body') not in nc.calls, nc.calls
	assert nc.response.closed


def test_get_file_content_returns_a_text_file_as_it_is():
	nc = _FakeAsyncNc(content_type='text/plain; charset=utf-8')
	assert _get_file_content(nc, '/notes.txt') == 'raw body'
	assert all(call[0] == 'DAV' for call in nc.calls), nc.calls


def test_get_file_content_refuses_a_too_large_text_file():
	nc = _FakeAsyncNc(raw_body='x' * (files_lib.MAX_FILE_SIZE + 1))
	result = _get_file_content(nc, '/huge.txt')
	assert result.startswith('Failed to read the file:') and 'too large' in result, result
	assert result.endswith(files_lib.SEARCH_INSTEAD), result


def test_get_file_content_refuses_a_too_large_file_without_downloading_it():
	nc = _FakeAsyncNc(content_length=str(files_lib.MAX_FILE_SIZE + 1))
	result = _get_file_content(nc, '/huge.log')
	assert result.startswith('Failed to read the file:') and 'too large' in result, result
	assert result.endswith(files_lib.SEARCH_INSTEAD), result
	assert f'the limit is {files_lib.MAX_FILE_SIZE} bytes' in result, result
	assert ('DAV', 'body') not in nc.calls, nc.calls
	assert nc.response.closed


def test_get_file_content_stops_reading_a_too_large_file_without_a_content_length():
	nc = _FakeAsyncNc(raw_body='x' * (files_lib.MAX_FILE_SIZE * 10), content_length='')
	result = _get_file_content(nc, '/huge.txt')
	assert result.startswith('Failed to read the file:') and 'too large' in result, result
	assert result.endswith(files_lib.SEARCH_INSTEAD), result
	assert nc.bytes_read < files_lib.MAX_FILE_SIZE * 2, nc.bytes_read
	assert nc.response.closed


def test_get_file_content_reads_a_file_without_a_charset():
	nc = _FakeAsyncNc(content_type='image/png', raw_body=b'\x89PNG\r\n')
	assert _get_file_content(nc, '/pic.png') == '�PNG\r\n'


def test_get_file_content_refuses_a_too_long_text_of_a_pdf():
	nc = _FakeAsyncNc(content_type=PDF, parsed='x' * (files_lib.MAX_FILE_SIZE + 1))
	result = _get_file_content(nc, '/Documents/long.pdf')
	assert result.startswith('Failed to read the file:') and 'too large' in result, result
	assert result.endswith(files_lib.SEARCH_INSTEAD), result


def test_get_file_content_returns_a_text_at_the_limit():
	nc = _FakeAsyncNc(raw_body='x' * files_lib.MAX_FILE_SIZE)
	assert _get_file_content(nc, '/notes.txt') == 'x' * files_lib.MAX_FILE_SIZE


def test_get_file_content_closes_the_response_on_an_error():
	error = RuntimeError('404 Not Found')
	nc = _FakeAsyncNc(http_error=error)
	try:
		_get_file_content(nc, '/missing.txt')
	except RuntimeError as e:
		assert e is error
	else:
		raise AssertionError('the error was not raised')
	assert ('DAV', 'body') not in nc.calls, nc.calls
	assert nc.response.closed


class _FakeOcsResponse:
	def __init__(self, data):
		self._data = data

	def json(self):
		return {'ocs': {'meta': {'statuscode': 400}, 'data': self._data}}


def test_get_file_content_explains_why_the_text_cannot_be_extracted():
	error = NextcloudException(400, 'Bad Request', response=_FakeOcsResponse('Invalid PDF data: Missing `%PDF-` header.'))
	nc = _FakeAsyncNc(content_type=PDF, parse_error=error)
	result = _get_file_content(nc, '/broken.pdf')
	assert result == 'Failed to read the file: Could not extract the text of the file: Invalid PDF data: Missing `%PDF-` header.', result


def test_an_error_without_a_reason_is_still_reported():
	nc = _FakeAsyncNc(content_type=DOCX, parse_error=NextcloudException(404, 'Not Found'))
	result = _get_file_content(nc, '/report.docx')
	assert result.startswith('Failed to read the file:') and 'Not Found' in result, result


def test_file_link_reads_the_text_of_a_large_pdf():
	# the PDF is larger than the limit, its text is not
	nc = _FakeAsyncNc()
	text = asyncio.run(files_lib.get_file_contents(nc, _node(PDF, files_lib.MAX_FILE_SIZE * 10)))
	assert text == 'The minutes'
	assert nc.calls == [('OCS', 'POST', {'fileId': 7})], nc.calls


def test_file_link_refuses_a_too_long_text():
	nc = _FakeAsyncNc(parsed='x' * (files_lib.MAX_FILE_SIZE + 1))
	try:
		asyncio.run(files_lib.get_file_contents(nc, _node(DOCX, 1000)))
	except RuntimeError as e:
		assert 'too large' in str(e), e
		assert str(e).endswith(files_lib.SEARCH_BY_ID_INSTEAD), e
	else:
		raise AssertionError('the text was returned')


def test_file_link_error_points_to_the_node_info_after_it():
	nc = _FakeAsyncNc(parsed='x' * (files_lib.MAX_FILE_SIZE + 1))
	node = _node(DOCX, 1000)

	async def get_file_node(nc, file_id):
		return node

	originals = files_lib.get_file_node, files_lib.format_fs_node
	files_lib.get_file_node, files_lib.format_fs_node = get_file_node, lambda fsnode: {'path': 'Documents/long.docx'}
	try:
		result = asyncio.run(files_lib.get_file_content_from_int_link(nc, 'https://cloud.example.com/f/7'))
	finally:
		files_lib.get_file_node, files_lib.format_fs_node = originals
	expected = f"{files_lib.SEARCH_BY_ID_INSTEAD}.\nMore info about the node:{{'path': 'Documents/long.docx'}}"
	assert expected in result, result


def test_only_types_the_assistant_parses_are_sent_to_it():
	assert files_lib.is_parseable('Application/PDF; charset=binary')
	assert files_lib.is_parseable('text/rtf')
	assert not files_lib.is_parseable('image/png')
	assert not files_lib.is_parseable('text/plain')


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
