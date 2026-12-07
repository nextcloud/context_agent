# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_mails: since and before, their paging and received_at.

Run standalone:

	PYTHONPATH=. python tests/test_mail_list_mails.py

or via pytest when available. The network layer is stubbed with a fake.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import mail  # noqa: E402

MESSAGES_PATH = '/ocs/v2.php/apps/mail/ocs/mailboxes/7/messages'
# 2026-11-24 07:30 UTC, 08:30 in Berlin (CET, +01:00)
NOV_24_0730_UTC = int(datetime(2026, 11, 24, 7, 30, tzinfo=timezone.utc).timestamp())

_user_counter = 0


class _FakeAsyncNc:
	"""Serves /cloud/user with the given profile timezone and records the Mail requests."""

	def __init__(self, profile_timezone, messages=None):
		global _user_counter
		_user_counter += 1
		# unique user per instance, so user_timezone_async's per-user cache does not leak between tests
		self._user_id = f"mail-test-{_user_counter}"
		self.profile_timezone = profile_timezone
		self.requests = []
		self.messages = messages or []
		self.logs = []

	async def log(self, level, content):
		self.logs.append((level, content))

	@property
	def user(self):
		async def _u():
			return self._user_id

		return _u()

	async def ocs(self, method, path, json=None, **kwargs):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': self.profile_timezone}
		self.requests.append({'method': method, 'path': path, 'json': json})
		if json.get('view') != 'singleton':
			return self.messages
		# like Mail: start is inclusive, the cursor exclusive, newest first, at most 100
		start = int(json['filter'].removeprefix('start:')) if 'filter' in json else 0
		cursor = json.get('cursor')
		matching = [
			m for m in self.messages
			if m['dateInt'] >= start and (cursor is None or m['dateInt'] < cursor)
		]
		matching.sort(key=lambda m: (m['dateInt'], m['databaseId']), reverse=True)
		return matching[:min(100, json['limit'])]


def _call(nc, **kwargs):
	tools = {t.name: t for t in asyncio.run(mail.get_tools(nc))}
	return asyncio.run(tools['list_mails'].coroutine(folder_id=7, **kwargs))


def _list(nc, **kwargs):
	_call(nc, **kwargs)
	request, = nc.requests
	assert request['path'] == MESSAGES_PATH, request
	return request['json']


def test_without_since_sends_only_the_limit():
	assert _list(_FakeAsyncNc("Europe/Berlin"), n_mails=5) == {'limit': 5}


def test_since_with_offset_becomes_an_exclusive_start_filter_on_single_mails():
	body = _list(_FakeAsyncNc("Europe/Berlin"), since='2026-11-24T07:30:00Z')
	assert body == {'limit': 31, 'view': 'singleton', 'filter': f'start:{NOV_24_0730_UTC + 1}'}, body


def test_naive_since_is_read_in_the_users_timezone():
	body = _list(_FakeAsyncNc("Europe/Berlin"), since='2026-11-24T08:30')
	assert body['filter'] == f'start:{NOV_24_0730_UTC + 1}', body


def _mails(*dates):
	return [{'databaseId': i, 'dateInt': d} for i, d in enumerate(dates, start=1)]


def test_mail_received_exactly_at_since_is_not_listed_again():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(NOV_24_0730_UTC, NOV_24_0730_UTC + 60))
	result = _call(nc, since='2026-11-24T07:30:00Z')
	assert [m['databaseId'] for m in result['mails']] == [2], result
	assert result['truncated'] is False, result


def test_since_fetches_further_pages_and_flags_the_rest():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*(NOV_24_0730_UTC + 10 * i for i in range(1, 251))))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=100)
	ids = [m['databaseId'] for m in result['mails']]
	assert ids == list(range(250, 150, -1)), ids
	assert result['truncated'] is True, result
	assert result['next_before'] == result['mails'][-1]['received_at'], result
	assert len(nc.requests) == 2, nc.requests


def test_since_lists_everything_when_it_fits():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*(NOV_24_0730_UTC + 10 * i for i in range(1, 81))))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=80)
	assert len(result['mails']) == 80 and result['truncated'] is False, result
	assert 'next_before' not in result, result


def test_mails_sharing_a_second_across_pages_are_neither_lost_nor_repeated():
	# 99 mails in distinct seconds, then 3 in one second across the end of the first page
	dates = [NOV_24_0730_UTC + 100 + i for i in range(99)] + [NOV_24_0730_UTC + 50] * 3
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*dates))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=101)
	ids = [m['databaseId'] for m in result['mails']]
	assert ids == list(range(99, 0, -1)), ids
	assert result['truncated'] is True, result
	older = _call(nc, since='2026-11-24T07:30:00Z', before=result['next_before'])
	assert sorted(m['databaseId'] for m in older['mails']) == [100, 101, 102], older
	assert older['truncated'] is False, older


def test_paging_with_next_before_lists_every_mail_once():
	dates = [NOV_24_0730_UTC + 1 + i // 6 for i in range(230)]  # six mails per second
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*dates))
	for n_mails in (1, 5, 30, 100):
		seen, before = [], None
		for _ in range(100):
			result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=n_mails, before=before)
			seen += [m['databaseId'] for m in result['mails']]
			if not result['truncated']:
				break
			before = result['next_before']
		assert sorted(seen) == list(range(1, 231)), (n_mails, len(seen))


def test_mails_of_one_second_are_not_split_even_for_a_small_n_mails():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(NOV_24_0730_UTC + 50, *[NOV_24_0730_UTC + 60] * 3))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=1)
	assert sorted(m['databaseId'] for m in result['mails']) == [2, 3, 4], result
	assert result['truncated'] is True, result
	older = _call(nc, since='2026-11-24T07:30:00Z', n_mails=1, before=result['next_before'])
	assert [m['databaseId'] for m in older['mails']] == [1] and older['truncated'] is False, older


def test_before_alone_lists_older_mails():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(NOV_24_0730_UTC - 60, NOV_24_0730_UTC, NOV_24_0730_UTC + 60))
	result = _call(nc, before='2026-11-24T08:30:00+01:00')
	assert [m['databaseId'] for m in result['mails']] == [1], result
	assert nc.requests[0]['json'] == {'limit': 31, 'view': 'singleton', 'cursor': NOV_24_0730_UTC}, nc.requests


def test_more_than_a_page_in_one_second_is_reported_and_older_mails_stay_reachable():
	dates = [NOV_24_0730_UTC + 60] * 150 + [NOV_24_0730_UTC + 50] * 2
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*dates))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=10)
	assert len(result['mails']) == mail.MAIL_PAGE_SIZE and result['truncated'] is True, len(result['mails'])
	assert result['next_before'] in result['missing'], result['missing']
	assert [level for level, _ in nc.logs] == [mail.LogLvl.WARNING], nc.logs
	older = _call(nc, since='2026-11-24T07:30:00Z', before=result['next_before'])
	assert sorted(m['databaseId'] for m in older['mails']) == [151, 152], older
	assert 'missing' not in older, older


def test_n_mails_is_capped_at_one_page():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(*(NOV_24_0730_UTC + 10 * i for i in range(1, 601))))
	result = _call(nc, since='2026-11-24T07:30:00Z', n_mails=10_000)
	assert len(result['mails']) == mail.MAIL_PAGE_SIZE and result['truncated'] is True, len(result['mails'])


def test_invalid_since_is_explained():
	try:
		_list(_FakeAsyncNc("Europe/Berlin"), since='yesterday')
	except ValueError as e:
		assert "since 'yesterday' is not an ISO datetime" in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_naive_since_without_profile_timezone_asks_for_an_offset():
	try:
		_list(_FakeAsyncNc(None), since='2026-11-24T08:30')
	except ValueError as e:
		assert 'no UTC offset' in str(e) and 'profile has no timezone' in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_messages_carry_received_at_in_the_users_timezone():
	messages = _call(_FakeAsyncNc("Europe/Berlin", [{'databaseId': 1, 'dateInt': NOV_24_0730_UTC}]))
	assert messages[0]['received_at'] == '2026-11-24T08:30:00+01:00', messages[0]


def test_mails_listed_with_since_carry_received_at():
	nc = _FakeAsyncNc("Europe/Berlin", _mails(NOV_24_0730_UTC + 60))
	result = _call(nc, since='2026-11-24T07:30:00Z')
	assert result['mails'][0]['received_at'] == '2026-11-24T08:31:00+01:00', result


def test_without_profile_timezone_received_at_is_utc():
	messages = _call(_FakeAsyncNc(None, [{'databaseId': 1, 'dateInt': NOV_24_0730_UTC}]))
	assert messages[0]['received_at'] == '2026-11-24T07:30:00+00:00', messages[0]


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
