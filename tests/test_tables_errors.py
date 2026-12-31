# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A request that Tables turns down is an error of the tool, with the reason Tables gives.

Run standalone:

	PYTHONPATH=. python tests/test_tables_errors.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from niquests import Response  # noqa: E402

from ex_app.lib.all_tools import tables  # noqa: E402
from ex_app.lib.graph import is_server_unavailable  # noqa: E402

CALLS = {
	'list_tables': {},
	'create_table': {'title': 'Inventory'},
	'update_table': {'table_id': 1, 'title': 'Inventory'},
	'delete_table': {'table_id': 1},
	'list_columns': {'table_id': 1},
	'create_column': {'table_id': 1, 'title': 'Price', 'column_type': 'number'},
	'update_column': {'column_id': 7, 'title': 'Price'},
	'delete_column': {'column_id': 7},
	'list_rows': {'table_id': 1},
	'create_row': {'table_id': 1, 'data': '{"7": 5}'},
	'update_row': {'row_id': 42, 'data': '{"7": 5}'},
	'delete_row': {'row_id': 42},
}


def _call(name, status, reason, content):
	# a real response, so that the tools only read what one has
	response = Response()
	response.status_code, response.reason, response._content = status, reason, content

	class _FakeAdapter:
		async def request(self, method, url, **kwargs):
			return response

	nc = SimpleNamespace(app_cfg=SimpleNamespace(endpoint='http://nc.test'), _session=SimpleNamespace(adapter=_FakeAdapter()))
	tool = {t.name: t for t in asyncio.run(tables.get_tools(nc))}[name]
	return asyncio.run(tool.ainvoke(CALLS[name]))


def _error(name, status, reason, content):
	try:
		result = _call(name, status, reason, content)
	except ValueError as exc:
		return exc
	raise AssertionError(f'expected ValueError from {name}, got {result!r}')


def test_every_tool_is_covered():
	nc = SimpleNamespace(app_cfg=SimpleNamespace(endpoint='http://nc.test'))
	assert {t.name for t in asyncio.run(tables.get_tools(nc))} == set(CALLS)


def test_failed_request_raises_the_message_of_tables():
	for name in CALLS:
		error = str(_error(name, 400, 'Bad Request', b'{"message": "Mandatory column cannot be empty."}'))
		assert error == 'The Tables request failed with HTTP 400: Mandatory column cannot be empty.', (name, error)


def test_failed_request_without_a_message_raises_the_reason():
	for content in (b'', b'[]', b'{}', b'<html></html>'):
		error = str(_error('list_rows', 404, 'Not Found', content))
		assert error == 'The Tables request failed with HTTP 404: Not Found', (content, error)


def test_only_a_busy_server_counts_as_unavailable():
	# 500 is also the answer for a row that does not exist
	for status, unavailable in ((400, False), (404, False), (429, True), (500, False), (503, True)):
		error = _error('update_row', status, 'Reason', b'')
		assert is_server_unavailable(error) is unavailable, status


def test_successful_request_returns_the_answer():
	for name in CALLS:
		assert json.loads(_call(name, 200, 'OK', b'{"id": 42}')) == {'id': 42}, name


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
