# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""get_file_content reads a part of a file by line numbers, also of a file too large to read whole.

Run via pytest. The network layer is stubbed with the fakes of test_files_parse_documents.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_files_parse_documents import PDF, _FakeAsyncNc  # noqa: E402

from ex_app.lib.all_tools import files  # noqa: E402
from ex_app.lib.all_tools.lib import files as files_lib  # noqa: E402

LOG = ''.join(f'line {n}\n' for n in range(1, 200_001))  # about 2.3 MB


def _read(nc, file_path, **lines):
	tools = {t.name: t for t in asyncio.run(files.get_tools(nc))}
	return asyncio.run(tools['get_file_content'].coroutine(file_path=file_path, **lines))


def _read_lines(data, from_line, to_line, chunk_size=7):
	async def chunks():
		for start in range(0, len(data), chunk_size):
			yield data[start:start + chunk_size]
	return asyncio.run(files_lib.read_lines(chunks(), from_line, to_line))


def test_reads_a_part_of_a_file_too_large_to_read_whole():
	nc = _FakeAsyncNc(raw_body=LOG)
	result = _read(nc, '/big.log', from_line=150_000, to_line=150_002)
	assert result == (
		'Lines 150000 to 150002 of /big.log:\nline 150000\nline 150001\nline 150002\n'
		'(the file goes on, read on from line 150003)'
	), result
	# the rest of the file is not downloaded
	assert nc.bytes_read < len(LOG), nc.bytes_read
	assert nc.response.closed


def test_reads_to_the_end():
	nc = _FakeAsyncNc(raw_body='a\nb\nc')
	assert _read(nc, '/x.txt', from_line=2) == 'Lines 2 to 3 of /x.txt:\nb\nc\n(the end of the file)'
	nc = _FakeAsyncNc(raw_body='a\nb\nc\n')
	assert _read(nc, '/x.txt', to_line=3) == 'Lines 1 to 3 of /x.txt:\na\nb\nc\n(the end of the file)'


def test_a_too_large_part_ends_with_its_last_whole_line():
	nc = _FakeAsyncNc(raw_body=LOG)
	result = _read(nc, '/big.log', from_line=1)
	first, *_, last = result.split('\n')
	assert first == 'Lines 1 to 10100 of /big.log:', first
	assert last == '(the file goes on, read on from line 10101)', last
	assert len(result) < files_lib.MAX_FILE_SIZE + 100


def test_line_numbers_are_those_of_find_text_in_file():
	data = b'one\r\ntwo\x0cstill two\nthree\n'
	assert _read_lines(data, 2, 3) == (b'two\x0cstill two\nthree\n', 3, False)
	for chunk_size in (1, 2, 5, 100):
		assert _read_lines(data, 3, 3, chunk_size) == (b'three\n', 3, False), chunk_size
		assert _read_lines(data, 1, 1, chunk_size) == (b'one\r\n', 1, True), chunk_size


def test_a_range_past_the_end():
	result = _read(_FakeAsyncNc(raw_body='a\nb\n'), '/x.txt', from_line=5, to_line=9)
	assert result == 'The file has only 2 lines.', result
	assert _read(_FakeAsyncNc(raw_body='a\nb'), '/x.txt', from_line=3) == 'The file has only 2 lines.'
	assert _read(_FakeAsyncNc(raw_body=''), '/x.txt', from_line=1) == 'The file is empty.'


def test_an_empty_line_is_read():
	assert _read(_FakeAsyncNc(raw_body='a\n\nc\n'), '/x.txt', from_line=2, to_line=2) == (
		'Lines 2 to 2 of /x.txt:\n\n(the file goes on, read on from line 3)'
	)


def test_an_invalid_range_is_refused():
	nc = _FakeAsyncNc()
	assert _read(nc, '/x.txt', from_line=0).startswith('Invalid line range 0 to None')
	assert _read(nc, '/x.txt', from_line=5, to_line=4).startswith('Invalid line range 5 to 4')
	assert nc.calls == []


def test_a_line_too_long_to_return():
	nc = _FakeAsyncNc(raw_body='x' * (files_lib.MAX_FILE_SIZE + 1))
	result = _read(nc, '/one-line.txt', from_line=1, to_line=1)
	limit = files_lib.MAX_FILE_SIZE
	assert result == (
		f'Failed to read the file: line 1 alone is larger than the limit of {limit} bytes. '
		'Find a text in it with find_text_in_file, which shows the part around a match'
	), result


def test_a_line_beyond_the_readable_size():
	data = b'x\n' * (files_lib.SEARCH_MAX_FILE_SIZE // 2 + 10)
	try:
		_read_lines(data, files_lib.SEARCH_MAX_FILE_SIZE // 2 + 5, None, chunk_size=65536)
	except RuntimeError as e:
		assert str(e).startswith(f'only its first {files_lib.SEARCH_MAX_FILE_SIZE} bytes can be read'), e
	else:
		raise AssertionError('read past the limit')


def test_reads_a_part_of_the_text_of_a_pdf():
	nc = _FakeAsyncNc(content_type=PDF, parsed='Title\n\nFirst page\x0cSecond page\nEnd')
	assert _read(nc, '/Documents/report.pdf', from_line=3, to_line=4) == (
		'Lines 3 to 4 of /Documents/report.pdf:\nFirst page\x0cSecond page\nEnd\n(the end of the file)'
	)


def test_does_not_return_a_part_of_a_file_that_is_not_text():
	result = _read(_FakeAsyncNc(content_type='image/png', raw_body='PNG\n\0\0\1\n' * 20_000), '/photo.png', from_line=1)
	assert result == 'Failed to read the file: its content is not text', result


def test_without_a_range_the_file_is_read_as_before():
	assert _read(_FakeAsyncNc(raw_body='a\nb\n'), '/x.txt') == 'a\nb\n'
	result = _read(_FakeAsyncNc(raw_body=LOG), '/big.log')
	assert result.startswith('Failed to read the file:') and result.endswith(files_lib.SEARCH_INSTEAD), result


def test_find_text_points_to_the_lines_around_a_match(monkeypatch):
	async def find(nc, file_path, text, context_lines):
		assert context_lines <= 3
		return '1 matching lines in /a.log:\n2: budget'
	monkeypatch.setattr(files, 'find_text_in_file_at_path', find)
	tool = {t.name: t for t in asyncio.run(files.get_tools(_FakeAsyncNc()))}['find_text_in_file']
	wide = asyncio.run(tool.coroutine(file_path='/a.log', text='budget', context_lines=5))
	assert wide.endswith('read more with get_file_content from_line and to_line)'), wide
	assert asyncio.run(tool.coroutine(file_path='/a.log', text='budget', context_lines=3)).endswith('2: budget')


def test_reads_the_last_lines():
	result = _read(_FakeAsyncNc(raw_body=LOG), '/big.log', from_line=-3)
	assert result == (
		'Lines 199998 to 200000 of /big.log:\nline 199998\nline 199999\nline 200000\n(the end of the file)'
	), result
	result = _read(_FakeAsyncNc(raw_body='a\nb\nc'), '/x.txt', from_line=-2)
	assert result == 'Lines 2 to 3 of /x.txt:\nb\nc\n(the end of the file)', result
	result = _read(_FakeAsyncNc(raw_body='a\nb\n'), '/x.txt', from_line=-9)
	assert result == 'Lines 1 to 2 of /x.txt:\na\nb\n(the end of the file)', result
	assert _read(_FakeAsyncNc(raw_body=''), '/x.txt', from_line=-1) == 'The file is empty.'


def test_reads_the_last_lines_of_a_pdf():
	nc = _FakeAsyncNc(content_type=PDF, parsed='Title\nFirst page\x0cSecond page\nEnd\n')
	assert _read(nc, '/report.pdf', from_line=-1) == 'Lines 3 to 3 of /report.pdf:\nEnd\n(the end of the file)'


def test_the_last_lines_of_a_too_large_file_are_refused():
	data = b'x\n' * (files_lib.SEARCH_MAX_FILE_SIZE // 2 + 10)
	try:
		_read_lines_from_end(data, -3)
	except RuntimeError as e:
		assert 'too large to count its lines from the end' in str(e), e
	else:
		raise AssertionError('read past the limit')


def test_a_count_from_the_end_goes_without_to_line():
	nc = _FakeAsyncNc()
	assert _read(nc, '/x.txt', from_line=-3, to_line=5).startswith('Invalid line range -3 to 5')
	assert nc.calls == []


def _read_lines_from_end(data, from_line):
	return asyncio.run(files_lib.read_part(files_lib.chunks_of(data), from_line, None))
