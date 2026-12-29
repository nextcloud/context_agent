# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""find_text_in_file returns only the matching lines of one file.

So a file too large for get_file_content can still be searched.

Run standalone:

	PYTHONPATH=. python tests/test_files_find_text.py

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
PARSE_FILE = '/ocs/v2.php/apps/assistant/api/v1/parse-file'


def _file(path, content, mimetype='text/plain', size=None):
	body = content.encode('utf-8') if isinstance(content, str) else content
	return SimpleNamespace(
		user_path=path,
		is_dir=False,
		body=body,
		info=SimpleNamespace(
			mimetype=mimetype, fileid=abs(hash(path)) % 100000, content_length=len(body) if size is None else size,
		),
	)


def _folder(path):
	return SimpleNamespace(user_path=path, is_dir=True)


class _FakeFiles:
	def __init__(self, nc):
		self._nc = nc

	async def by_path(self, path):
		node = self._nc.nodes.get(path)
		if node is None:
			raise NextcloudException(404, 'Not Found')
		return node

	async def download(self, node):
		self._nc.downloaded.append(node.user_path)
		return node.body


class _FakeAsyncNc:
	def __init__(self, *nodes, parse_error=None):
		self.nodes = {node.user_path: node for node in nodes}
		self.parse_error = parse_error
		self.downloaded = []
		self.parsed = []
		self._session = SimpleNamespace()

	async def ocs(self, method, path, json=None, response_type=None, params=None):
		assert path == PARSE_FILE, path
		node = next(n for n in self.nodes.values() if not n.is_dir and n.info.fileid == json['fileId'])
		self.parsed.append(node.user_path)
		if self.parse_error:
			raise self.parse_error
		return {'parsedText': node.body.decode('utf-8')}


def _find(nc, path='/plan.md', text='budget', context_lines=1):
	original = files_lib.AsyncFilesAPI
	files_lib.AsyncFilesAPI = lambda session: _FakeFiles(nc)
	try:
		return asyncio.run(files_lib.find_text_in_file(nc, path, text, context_lines))
	finally:
		files_lib.AsyncFilesAPI = original


PLAN = _file('/plan.md', 'Kickoff\nThe BUDGET is due Friday\nNext meeting Monday\nold budget draft\n')


def test_returns_only_the_matching_lines_with_line_numbers_and_context():
	result = _find(_FakeAsyncNc(PLAN))
	assert result == (
		'2 matching lines in /plan.md:\n'
		'1- Kickoff\n2: The BUDGET is due Friday\n3- Next meeting Monday\n4: old budget draft'
	), result


def test_without_context_lines_only_the_matching_lines_are_shown():
	result = _find(_FakeAsyncNc(PLAN), context_lines=0)
	assert result.splitlines()[1:] == ['2: The BUDGET is due Friday', '4: old budget draft'], result


def test_searches_the_text_of_a_pdf_without_downloading_it():
	nc = _FakeAsyncNc(_file('/minutes.pdf', 'Agenda\nBudget approved', mimetype=PDF))
	result = _find(nc, '/minutes.pdf')
	assert result.endswith('1- Agenda\n2: Budget approved'), result
	assert nc.parsed == ['/minutes.pdf'] and nc.downloaded == [], (nc.parsed, nc.downloaded)


def test_searches_a_file_too_large_for_get_file_content():
	text = 'filler line\n' * (files_lib.MAX_FILE_SIZE // 10) + 'the budget line\n'
	result = _find(_FakeAsyncNc(_file('/big.log', text)), '/big.log', context_lines=0)
	assert len(text) > files_lib.MAX_FILE_SIZE
	assert result == f'1 matching lines in /big.log:\n{files_lib.MAX_FILE_SIZE // 10 + 1}: the budget line', result


def test_lines_are_numbered_as_in_a_text_editor():
	# a form feed, e.g. a page break in the text of a PDF, does not start a new line
	text = 'one\r\ntwo\x0cstill two\nthree budget\n'
	result = _find(_FakeAsyncNc(_file('/a.txt', text)), '/a.txt')
	assert result == '1 matching lines in /a.txt:\n2- two\x0cstill two\n3: three budget', repr(result)


def test_no_matches_is_said_plainly():
	assert _find(_FakeAsyncNc(PLAN), text='invoice') == 'No matches in /plan.md.'


def test_only_the_first_matches_are_shown_with_the_total():
	nc = _FakeAsyncNc(_file('/a.txt', 'budget\n' * 80))
	result = _find(nc, '/a.txt', context_lines=0)
	lines = result.splitlines()
	assert lines[0] == '80 matching lines in /a.txt:', lines[0]
	assert len(lines) == files_lib.SEARCH_MAX_MATCHES + 2, len(lines)
	assert lines[-1] == '(only the first 50 are shown, search for a more specific text)', lines[-1]


def test_a_match_after_the_limit_is_still_shown_as_context_of_the_last_one():
	nc = _FakeAsyncNc(_file('/a.txt', 'budget\n' * 52))
	lines = _find(nc, '/a.txt').splitlines()
	assert lines[0] == '52 matching lines in /a.txt:', lines[0]
	assert lines[-2:] == ['51: budget', '(only the first 50 are shown, search for a more specific text)'], lines[-2:]


def test_long_matching_lines_stop_at_the_output_limit():
	# 50 matches with 3 context lines of 300 characters each would come close to MAX_FILE_SIZE
	text = ('x' * 400 + '\n') * 3 + ('budget ' + 'y' * 400 + '\n' + ('x' * 400 + '\n') * 6) * 50
	result = _find(_FakeAsyncNc(_file('/long.log', text)), '/long.log', context_lines=3)
	lines = result.splitlines()
	assert lines[0] == '50 matching lines in /long.log:', lines[0]
	shown = sum(1 for line in lines[1:-1] if ': budget' in line)
	assert 0 < shown < 50, shown
	assert lines[-1] == (
		f'(only the first {shown} are shown, search for a more specific text or with fewer context_lines)'
	), lines[-1]
	assert len(result) < files_lib.SEARCH_MAX_OUTPUT_LENGTH + 10 * files_lib.SEARCH_MAX_LINE_LENGTH, len(result)


def test_a_text_file_without_a_known_type_is_searched():
	nc = _FakeAsyncNc(
		_file('/server.log', 'started\nbudget service crashed\n', mimetype='application/octet-stream'),
		_file('/data.bin', b'\x00\x01budget', mimetype='application/octet-stream'),
		_file('/latin1.bin', 'budget caf\xe9'.encode('latin-1'), mimetype='application/octet-stream'),
	)
	assert _find(nc, '/server.log', context_lines=0) == '1 matching lines in /server.log:\n2: budget service crashed'
	assert _find(nc, '/data.bin') == (
		'Cannot search /data.bin: it is of content type application/octet-stream and its content is not text'
	)
	assert 'its content is not text' in _find(nc, '/latin1.bin')


def test_files_that_cannot_be_searched_say_why():
	nc = _FakeAsyncNc(
		_folder('/Projects'),
		_file('/photo.png', b'\x89PNG budget', mimetype='image/png'),
		_file('/huge.txt', 'budget', size=files_lib.SEARCH_MAX_FILE_SIZE + 1),
		_file('/huge.pdf', 'budget\n' * (files_lib.SEARCH_MAX_FILE_SIZE // 7 + 1), mimetype=PDF),
	)
	assert 'it is a folder' in _find(nc, '/Projects')
	assert 'image/png, which has no text to search' in _find(nc, '/photo.png')
	huge = _find(nc, '/huge.txt')
	limit = files_lib.SEARCH_MAX_FILE_SIZE
	assert huge.endswith(f'it is larger than the limit of {limit} bytes. {files_lib.SEARCH_ONLY_BEGINNING}'), huge
	assert f'its text is larger than the limit of {files_lib.SEARCH_MAX_FILE_SIZE} bytes. ' in _find(nc, '/huge.pdf')
	assert 'get_file_tree' in _find(nc, '/Projects')
	assert nc.downloaded == [], nc.downloaded


def test_a_document_whose_text_cannot_be_extracted_is_reported():
	nc = _FakeAsyncNc(_file('/broken.pdf', 'budget', mimetype=PDF), parse_error=NextcloudException(400, 'Invalid PDF'))
	result = _find(nc, '/broken.pdf')
	assert result.startswith('Cannot search /broken.pdf: Could not extract the text of the file:'), result
	assert 'Invalid PDF' in result, result


def test_a_file_that_takes_too_long_to_read_is_reported():
	nc = _FakeAsyncNc(_file('/slow.pdf', 'budget', mimetype=PDF))
	original_ocs = nc.ocs

	async def slow_ocs(*args, **kwargs):
		await asyncio.sleep(1)
		return await original_ocs(*args, **kwargs)
	nc.ocs = slow_ocs
	original_timeout = files_lib.SEARCH_FILE_TIMEOUT
	files_lib.SEARCH_FILE_TIMEOUT = 0.05
	try:
		result = _find(nc, '/slow.pdf')
	finally:
		files_lib.SEARCH_FILE_TIMEOUT = original_timeout
	expected = 'Cannot search /slow.pdf: reading it took longer than 0.05 seconds. ' + files_lib.SEARCH_NO_OTHER_WAY
	assert result == expected, result


def test_a_missing_file_is_reported():
	assert _find(_FakeAsyncNc(), '/nope.txt') == 'Not found: /nope.txt'


def test_a_long_line_is_cut_around_the_match():
	line = 'x' * 1000 + ' budget ' + 'y' * 1000
	result = _find(_FakeAsyncNc(_file('/long.txt', line)), '/long.txt')
	shown = result.split('\n1: ', 1)[1]
	assert 'budget' in shown and shown.startswith('…') and shown.endswith('…'), shown
	assert len(shown) <= files_lib.SEARCH_MAX_LINE_LENGTH + 2, len(shown)


def test_a_long_line_is_cut_around_the_match_after_letters_that_casefold_to_more():
	line = 'ß' * 400 + ' Hauptstraße ' + 'x' * 400
	out = _find(_FakeAsyncNc(_file('/plan.md', line)), text='strasse', context_lines=0)
	assert 'Hauptstraße' in out


def test_a_text_on_several_lines_or_too_short_is_refused():
	for text, reason in (('budget\ndraft', 'one line'), (' a ', 'at least 2 characters')):
		try:
			_find(_FakeAsyncNc(PLAN), text=text)
		except ValueError as e:
			assert reason in str(e), e
		else:
			raise AssertionError(f'{text!r} was accepted')


def test_the_tool_refuses_a_path_traversal():
	nc = _FakeAsyncNc(PLAN)
	tools = {t.name: t for t in asyncio.run(files.get_tools(nc))}
	try:
		asyncio.run(tools['find_text_in_file'].coroutine(file_path='/a/../../plan.md', text='budget'))
	except ValueError as e:
		assert 'traversal' in str(e)
	else:
		raise AssertionError('the traversal was accepted')


if __name__ == '__main__':
	for name, function in list(globals().items()):
		if name.startswith('test_'):
			function()
			print('ok', name)
