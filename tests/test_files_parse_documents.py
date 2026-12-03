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
	def __init__(self, content_type, text):
		self.status_code = 200
		self.headers = {'Content-Type': content_type}
		self.text = text

	def raise_for_status(self):
		pass


class _FakeDavAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, **kwargs):
		self._nc.calls.append(('DAV', method))
		return _FakeResponse(self._nc.content_type, 'raw body')


class _FakeAsyncNc:
	def __init__(self, content_type='text/plain', parsed='The minutes', parse_error=None):
		self.calls = []
		self.content_type = content_type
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


def test_get_file_content_returns_a_text_file_as_it_is():
	nc = _FakeAsyncNc(content_type='text/plain; charset=utf-8')
	assert _get_file_content(nc, '/notes.txt') == 'raw body'
	assert all(call[0] == 'DAV' for call in nc.calls), nc.calls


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
	else:
		raise AssertionError('the text was returned')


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
