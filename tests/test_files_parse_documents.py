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


class _FakeAddinFiles:
	def __init__(self, nc, size=1000):
		self.nc = nc
		self.node = _node(nc.content_type, size)
		self.node.user_path = '/Documents/minutes.pdf'

	async def by_path(self, path):
		assert path == '/Documents/minutes.pdf'
		return self.node

	async def by_id(self, file_id):
		assert file_id == 7
		return self.node

class _FakeAddin:
	def __init__(self, outcome):
		self.outcome = outcome
		self.calls = 0

	def supports(self, mimetype):
		return mimetype == PDF

	async def extract(self, document):
		assert document == b'%PDF-1.4\n'
		self.calls += 1
		if isinstance(self.outcome, Exception):
			raise self.outcome
		return self.outcome


def _with_addins(nc, addins, *, by_link=False, size=1000, document=b'%PDF-1.4\n'):
	nc.raw_body = document
	originals = files_lib.AsyncFilesAPI, files_lib.load_task_addins
	files_lib.AsyncFilesAPI = lambda session: _FakeAddinFiles(nc, size)
	files_lib.load_task_addins = lambda task, builtins: addins
	try:
		if by_link:
			return asyncio.run(files_lib.get_file_contents(nc, _node(PDF, size)))
		return _get_file_content(nc, '/Documents/minutes.pdf')
	finally:
		files_lib.AsyncFilesAPI, files_lib.load_task_addins = originals


def test_selected_addin_runs_before_assistant_for_file_path():
	nc = _FakeAsyncNc(content_type=PDF)
	addin = _FakeAddin('Add-in text')
	assert _with_addins(nc, [addin]) == 'Add-in text'
	assert addin.calls == 1
	assert ('DAV', 'body') in nc.calls
	assert not any(call[0] == 'OCS' for call in nc.calls)
	assert nc.response.closed


def test_addins_fall_through_in_order_to_assistant():
	nc = _FakeAsyncNc(content_type=PDF)
	first = _FakeAddin(None)
	second = _FakeAddin(RuntimeError('Cannot parse'))
	assert _with_addins(nc, [first, second]) == 'The minutes'
	assert first.calls == second.calls == 1
	assert ('OCS', 'POST', {'filePath': '/Documents/minutes.pdf'}) in nc.calls


def test_addin_reads_file_link_through_current_user_session():
	nc = _FakeAsyncNc(content_type=PDF)
	assert _with_addins(nc, [_FakeAddin('Linked text')], by_link=True) == 'Linked text'
	assert ('DAV', 'body') in nc.calls
	assert not any(call[0] == 'OCS' for call in nc.calls)


def test_addin_permission_error_does_not_fall_through():
	nc = _FakeAsyncNc(content_type=PDF)
	result = _with_addins(nc, [_FakeAddin(files_lib.AddinPermissionDenied('PDF extraction denied'))])
	assert result == 'Failed to read the file: PDF extraction denied', result
	assert not any(call[0] == 'OCS' for call in nc.calls)


def test_oversize_addin_input_falls_back_without_download():
	nc = _FakeAsyncNc(content_type=PDF)
	assert _with_addins(nc, [_FakeAddin('Unused')], size=files_lib.MAX_ADDIN_FILE_SIZE + 1) == 'The minutes'
	assert ('DAV', 'body') not in nc.calls
	assert ('OCS', 'POST', {'filePath': '/Documents/minutes.pdf'}) in nc.calls


def test_stream_limit_falls_back_when_file_is_larger_than_reported():
	nc = _FakeAsyncNc(content_type=PDF)
	limit = files_lib.MAX_ADDIN_FILE_SIZE
	files_lib.MAX_ADDIN_FILE_SIZE = 8
	try:
		assert _with_addins(nc, [_FakeAddin('Unused')], size=7) == 'The minutes'
	finally:
		files_lib.MAX_ADDIN_FILE_SIZE = limit
	assert ('DAV', 'body') in nc.calls
	assert ('OCS', 'POST', {'filePath': '/Documents/minutes.pdf'}) in nc.calls


def test_selected_addin_can_support_a_new_document_type():
	nc = _FakeAsyncNc(content_type='application/x-special')

	class SpecialAddin:
		def supports(self, mimetype):
			return mimetype == 'application/x-special'

		async def extract(self, document):
			assert document == b'special bytes'
			return 'Special text'

	assert _with_addins(nc, [SpecialAddin()], document=b'special bytes') == 'Special text'
	assert ('DAV', 'body') in nc.calls
	assert not any(call[0] == 'OCS' and call[1] == 'POST' for call in nc.calls)


def test_new_document_type_does_not_fall_through_to_raw_or_assistant():
	nc = _FakeAsyncNc(content_type='application/x-special')

	class SpecialAddin:
		def supports(self, mimetype):
			return mimetype == 'application/x-special'

		async def extract(self, document):
			return None

	result = _with_addins(nc, [SpecialAddin()], document=b'special bytes')
	assert result == 'Failed to read the file: No selected add-in could extract text from this file type'
	assert not any(call[0] == 'OCS' and call[1] == 'POST' for call in nc.calls)


def test_task_addins_are_opt_in_and_ordered():
	from ex_app.lib.all_tools.lib import load_task_addins

	name = 'CONTEXT_AGENT_FILE_TEXT_ADDINS'
	original = os.environ.get(name)
	try:
		os.environ.pop(name, None)
		assert load_task_addins('file_text', {'first': lambda: 'first'}) == []
		os.environ[name] = 'second,missing,first,second'
		assert load_task_addins('file_text', {'first': lambda: 'first', 'second': lambda: 'second'}) == [
			'second', 'first',
		]
	finally:
		if original is None:
			os.environ.pop(name, None)
		else:
			os.environ[name] = original


def test_entry_point_discovery_failure_keeps_built_in_fallback():
	from ex_app.lib.all_tools import lib as addins_lib

	def unavailable(group):
		raise RuntimeError('metadata unavailable')

	original_entry_points = addins_lib.entry_points
	original_setting = os.environ.get('CONTEXT_AGENT_FILE_TEXT_ADDINS')
	addins_lib.entry_points = unavailable
	os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = 'builtin'
	try:
		assert addins_lib.load_task_addins('file_text', {'builtin': lambda: 'available'}) == ['available']
	finally:
		addins_lib.entry_points = original_entry_points
		if original_setting is None:
			os.environ.pop('CONTEXT_AGENT_FILE_TEXT_ADDINS', None)
		else:
			os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = original_setting


def test_external_task_entry_point_is_loaded_only_when_selected():
	from ex_app.lib.all_tools import lib as addins_lib

	class FakeEntryPoint:
		name = 'external'

		def load(self):
			return lambda: 'external instance'

	original_entry_points = addins_lib.entry_points
	original_setting = os.environ.get('CONTEXT_AGENT_FILE_TEXT_ADDINS')
	addins_lib.entry_points = lambda group: [FakeEntryPoint()]
	try:
		os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = 'external'
		assert addins_lib.load_task_addins('file_text') == ['external instance']
	finally:
		addins_lib.entry_points = original_entry_points
		if original_setting is None:
			os.environ.pop('CONTEXT_AGENT_FILE_TEXT_ADDINS', None)
		else:
			os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = original_setting


def test_missing_poppler_executable_uses_assistant():
	nc = _FakeAsyncNc(content_type=PDF)
	original_access = files_lib.os.access
	original_setting = os.environ.get('CONTEXT_AGENT_FILE_TEXT_ADDINS')
	files_lib.os.access = lambda path, mode: False
	os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = 'poppler'
	try:
		assert _get_file_content(nc, '/Documents/minutes.pdf') == 'The minutes'
	finally:
		files_lib.os.access = original_access
		if original_setting is None:
			os.environ.pop('CONTEXT_AGENT_FILE_TEXT_ADDINS', None)
		else:
			os.environ['CONTEXT_AGENT_FILE_TEXT_ADDINS'] = original_setting
	assert ('OCS', 'POST', {'filePath': '/Documents/minutes.pdf'}) in nc.calls


def _sample_pdf():
	stream = b'BT /F1 12 Tf 20 100 Td (Hello add-in) Tj ET'
	objects = (
		b'<< /Type /Catalog /Pages 2 0 R >>',
		b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
		b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] '
		b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
		b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
		b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
	)
	document = b'%PDF-1.4\n'
	offsets = [0]
	for index, body in enumerate(objects, start=1):
		offsets.append(len(document))
		document += f'{index} 0 obj\n'.encode() + body + b'\nendobj\n'
	xref_offset = len(document)
	document += f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode()
	document += b''.join(f'{offset:010d} 00000 n \n'.encode() for offset in offsets[1:])
	document += f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n'.encode()
	return document


def test_poppler_extracts_text_when_installed():
	if not os.access(files_lib.PDFTOTEXT_PATH, os.X_OK):
		return
	text = asyncio.run(files_lib.PopplerPdfTextAddin().extract(_sample_pdf()))
	assert 'Hello add-in' in text, text


def test_addin_output_limit_is_terminal():
	nc = _FakeAsyncNc(content_type=PDF)
	original = files_lib.MAX_ADDIN_TEXT_SIZE
	files_lib.MAX_ADDIN_TEXT_SIZE = 8
	try:
		result = _with_addins(nc, [_FakeAddin('Much longer text')])
	finally:
		files_lib.MAX_ADDIN_TEXT_SIZE = original
	assert result == 'Failed to read the file: Document text exceeds the add-in output limit', result
	assert not any(call[0] == 'OCS' for call in nc.calls)


def test_addin_uses_same_search_path():
	nc = _FakeAsyncNc(content_type=PDF)
	nc.raw_body = b'%PDF-1.4\n'
	originals = files_lib.AsyncFilesAPI, files_lib.load_task_addins
	files_lib.AsyncFilesAPI = lambda session: _FakeAddinFiles(nc)
	files_lib.load_task_addins = lambda task, builtins: [_FakeAddin('Budget approved')]
	try:
		assert asyncio.run(files_lib._read_searchable_text(nc, _node(PDF, 1000))) == 'Budget approved'
	finally:
		files_lib.AsyncFilesAPI, files_lib.load_task_addins = originals
	assert not any(call[0] == 'OCS' for call in nc.calls)


class _FakeProcess:
	def __init__(self, returncode):
		self.returncode = returncode
		self.killed = False

	def kill(self):
		self.killed = True
		self.returncode = -9

	async def wait(self):
		return self.returncode


def test_poppler_permission_exit_is_terminal():
	process = _FakeProcess(3)
	captured = []

	async def create_process(*args, **kwargs):
		captured.extend(args)
		return process

	async def read_limited(process, document):
		return b''

	originals = files_lib.asyncio.create_subprocess_exec, files_lib.PopplerPdfTextAddin._read_limited
	files_lib.asyncio.create_subprocess_exec = create_process
	files_lib.PopplerPdfTextAddin._read_limited = staticmethod(read_limited)
	try:
		try:
			asyncio.run(files_lib.PopplerPdfTextAddin().extract(b'%PDF-1.4\n'))
		except files_lib.AddinPermissionDenied:
			pass
		else:
			raise AssertionError('permission failure was ignored')
	finally:
		files_lib.asyncio.create_subprocess_exec, files_lib.PopplerPdfTextAddin._read_limited = originals
	assert captured == [files_lib.PDFTOTEXT_PATH, '-enc', 'UTF-8', '-layout', '-', '-']


def test_poppler_timeout_kills_child():
	process = _FakeProcess(None)

	async def create_process(*args, **kwargs):
		return process

	async def read_limited(process, document):
		raise TimeoutError

	originals = files_lib.asyncio.create_subprocess_exec, files_lib.PopplerPdfTextAddin._read_limited
	files_lib.asyncio.create_subprocess_exec = create_process
	files_lib.PopplerPdfTextAddin._read_limited = staticmethod(read_limited)
	try:
		try:
			asyncio.run(files_lib.PopplerPdfTextAddin().extract(b'%PDF-1.4\n'))
		except files_lib.AddinLimitExceeded:
			pass
		else:
			raise AssertionError('timeout was ignored')
	finally:
		files_lib.asyncio.create_subprocess_exec, files_lib.PopplerPdfTextAddin._read_limited = originals
	assert process.killed


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f"ok  {name}")
