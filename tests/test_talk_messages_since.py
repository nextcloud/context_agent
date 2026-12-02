# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_messages_in_conversation: since and before, their paging and sent_at.

Run standalone:

	PYTHONPATH=. python tests/test_talk_messages_since.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api.talk import Conversation, ConversationType, TalkMessage  # noqa: E402

from ex_app.lib.all_tools import talk  # noqa: E402

TOKEN = 'abc123'
# 2026-11-24 07:30 UTC, 08:30 in Berlin (CET, +01:00)
NOV_24_0730_UTC = int(datetime(2026, 11, 24, 7, 30, tzinfo=timezone.utc).timestamp())

_user_counter = 0


class _Response:
	def __init__(self, status_code, data=None, last_given=None):
		self.status_code = status_code
		self._data = data
		self.headers = {'X-Chat-Last-Given': str(last_given)} if last_given is not None else {}

	def json(self):
		return {'ocs': {'meta': {'status': 'ok'}, 'data': self._data}}


class _FakeTalk:
	def __init__(self, messages):
		self._messages = messages

	async def get_user_conversations(self):
		return [Conversation({
			'displayName': 'Team', 'token': TOKEN, 'type': ConversationType.GROUP, 'unreadMessages': 0, 'lastActivity': 0,
		})]

	async def receive_messages(self, conversation, look_in_future, limit):
		newest = sorted(self._messages, key=lambda m: m['id'], reverse=True)[:limit]
		return [TalkMessage(m) for m in newest]


class _AppCfg:
	endpoint = 'http://nc'


class _FakeAsyncNc:
	"""Serves /cloud/user with the given profile timezone and Talk's chat history like Talk does."""

	def __init__(self, profile_timezone, messages, hidden=(), status_code=200):
		global _user_counter
		_user_counter += 1
		# unique user per instance, so user_timezone_async's per-user cache does not leak between tests
		self._user_id = f"talk-since-test-{_user_counter}"
		self.profile_timezone = profile_timezone
		self.messages = messages
		self.hidden = set(hidden)
		self.status_code = status_code
		self.requests = []
		self.app_cfg = _AppCfg()
		self.talk = _FakeTalk(messages)

	@property
	def user(self):
		async def _u():
			return self._user_id

		return _u()

	async def ocs(self, method, path, json=None, **kwargs):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': self.profile_timezone}
		raise AssertionError(f"unexpected OCS call {method} {path}")

	def history(self, url, params):
		"""Like Talk: older than lastKnownMessageId, newest first, 304 when there are none."""
		assert url == f'http://nc/ocs/v2.php/apps/spreed/api/v1/chat/{TOKEN}', url
		self.requests.append(params)
		if self.status_code != 200:
			return _Response(self.status_code)
		last_known = params.get('lastKnownMessageId')
		older = [m for m in self.messages if last_known is None or m['id'] < last_known]
		page = sorted(older, key=lambda m: m['id'], reverse=True)[:params['limit']]
		if not page:
			return _Response(304)
		# Talk leaves out what the user can't see, but still names the oldest message it looked at
		return _Response(200, [m for m in page if m['id'] not in self.hidden], last_given=page[-1]['id'])


async def _fake_nc_request(nc, method, url, params=None, headers=None, **kwargs):
	assert method == 'GET'
	assert headers['OCS-APIRequest'] == 'true'
	return nc.history(url, params)


def _message(message_id, timestamp):
	return {
		'id': message_id,
		'timestamp': timestamp,
		'actorType': 'users',
		'actorId': 'anna',
		'actorDisplayName': 'Anna',
		'message': f'message {message_id}',
		'messageParameters': [],
		'isReplyable': True,
	}


def _history(*timestamps):
	"""Messages with ids 1, 2, ... sent at the given timestamps (oldest first)."""
	return [_message(i + 1, ts) for i, ts in enumerate(timestamps)]


def _call(nc, **kwargs):
	tools = {t.name: t for t in asyncio.run(talk.get_tools(nc))}
	real_request, talk.nc_request = talk.nc_request, _fake_nc_request
	try:
		return json.loads(asyncio.run(tools['list_messages_in_conversation'].coroutine(conversation_name='Team', **kwargs)))
	finally:
		talk.nc_request = real_request


def _ids(result):
	return [m['id'] for m in result['messages']]


def _iso(timestamp):
	return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def test_without_since_lists_as_before_with_sent_at():
	nc = _FakeAsyncNc('Europe/Berlin', _history(NOV_24_0730_UTC, NOV_24_0730_UTC + 60))
	result = _call(nc, n_messages=5)
	assert _ids(result) == [2, 1], result
	assert 'truncated' not in result and 'next_before_id' not in result, result
	assert result['messages'][1]['sent_at'] == '2026-11-24T08:30:00+01:00', result
	assert nc.requests == [], 'without since the history is not paged'


def test_since_is_exclusive():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC - 1, NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	result = _call(nc, since=_iso(NOV_24_0730_UTC))
	assert _ids(result) == [3], result
	assert result['truncated'] is False and 'next_before_id' not in result, result


def test_naive_since_is_read_in_the_users_timezone():
	nc = _FakeAsyncNc('Europe/Berlin', _history(NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	assert _ids(_call(nc, since='2026-11-24T08:30:00')) == [2]


def test_naive_since_without_profile_timezone_is_an_error():
	nc = _FakeAsyncNc(None, _history(NOV_24_0730_UTC))
	try:
		_call(nc, since='2026-11-24T08:30:00')
	except ValueError as e:
		assert 'no UTC offset' in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_invalid_since_is_an_error():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC))
	try:
		_call(nc, since='yesterday')
	except ValueError as e:
		assert "since 'yesterday' is not an ISO datetime" in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_before_is_exclusive():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC - 1, NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	assert _ids(_call(nc, before=_iso(NOV_24_0730_UTC))) == [1]


def test_history_is_read_without_marking_read_or_setting_the_user_online():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC))
	_call(nc, since=_iso(NOV_24_0730_UTC - 1))
	assert nc.requests[0] == {'lookIntoFuture': 0, 'limit': 200, 'noStatusUpdate': 1}, nc.requests


def test_stops_paging_at_since():
	# 500 messages, one per second; since leaves the newest 10
	nc = _FakeAsyncNc('UTC', _history(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC + 489))
	assert _ids(result) == list(range(500, 490, -1)), result
	assert len(nc.requests) == 1, nc.requests


def test_pages_past_messages_hidden_from_the_user():
	# a whole page the user can't see (e.g. expired messages) is followed by older visible ones
	messages = _history(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 300))
	nc = _FakeAsyncNc('UTC', messages, hidden=range(101, 301))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), n_messages=5)
	assert _ids(result) == [100, 99, 98, 97, 96], result
	assert nc.requests[1]['lastKnownMessageId'] == 101, nc.requests


def test_truncated_paging_returns_every_message_once():
	# six messages per second, so batches end inside a second
	timestamps = [NOV_24_0730_UTC + i // 6 for i in range(450)]
	for n_messages in (1, 5, 30, 200):
		nc = _FakeAsyncNc('UTC', _history(*timestamps))
		seen = []
		before_id = None
		while True:
			result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), before_id=before_id, n_messages=n_messages)
			assert len(result['messages']) <= n_messages, (n_messages, len(result['messages']))
			seen.extend(_ids(result))
			if not result['truncated']:
				break
			before_id = result['next_before_id']
			assert before_id == result['messages'][-1]['id'], result
		assert sorted(seen) == list(range(1, 451)), (n_messages, len(seen), len(set(seen)))
		assert len(seen) == len(set(seen)), n_messages


def test_one_second_with_more_messages_than_asked_for_is_split():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC, *[NOV_24_0730_UTC + 1] * 1500))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), n_messages=30)
	assert _ids(result) == list(range(1501, 1471, -1)), result
	assert result['truncated'] is True and result['next_before_id'] == 1472, result


def test_before_id_alone_lists_older_messages():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC, NOV_24_0730_UTC + 1, NOV_24_0730_UTC + 2))
	result = _call(nc, before_id=3)
	assert _ids(result) == [2, 1] and result['truncated'] is False, result
	assert nc.requests[0]['lastKnownMessageId'] == 3, nc.requests


def test_message_with_an_earlier_timestamp_does_not_hide_newer_ones():
	# Talk orders by id; message 3 carries an older time (e.g. a federated message with the remote clock)
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC, NOV_24_0730_UTC + 10, NOV_24_0730_UTC - 100, NOV_24_0730_UTC + 20))
	result = _call(nc, since=_iso(NOV_24_0730_UTC + 5))
	assert _ids(result) == [4, 2] and result['truncated'] is False, result


def test_n_messages_is_capped_at_a_page():
	nc = _FakeAsyncNc('UTC', _history(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 300)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), n_messages=1000)
	assert len(result['messages']) == 200 and result['truncated'] is True, len(result['messages'])


def test_before_far_back_continues_where_paging_stopped():
	pages, talk.MAX_HISTORY_PAGES = talk.MAX_HISTORY_PAGES, 2
	try:
		nc = _FakeAsyncNc('UTC', _history(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
		result = _call(nc, before=_iso(NOV_24_0730_UTC + 10))
		assert result['messages'] == [] and result['truncated'] is True, result
		# the 400 newer messages were looked at already, the next call starts below them
		assert result['next_before_id'] == 101, result
		result = _call(nc, before=_iso(NOV_24_0730_UTC + 10), before_id=101)
		assert _ids(result) == list(range(10, 0, -1)) and result['truncated'] is False, result
	finally:
		talk.MAX_HISTORY_PAGES = pages


def test_talk_error_is_reported():
	nc = _FakeAsyncNc('UTC', _history(NOV_24_0730_UTC), status_code=404)
	try:
		_call(nc, since=_iso(NOV_24_0730_UTC - 1))
	except ValueError as e:
		assert 'HTTP 404' in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_empty_conversation():
	nc = _FakeAsyncNc('UTC', [])
	result = _call(nc, since=_iso(NOV_24_0730_UTC))
	assert result['messages'] == [] and result['truncated'] is False, result


if __name__ == "__main__":
	failed = 0
	for name, fn in sorted(globals().items()):
		if name.startswith("test_") and callable(fn):
			try:
				fn()
				print(f"PASS {name}")
			except Exception as exc:
				failed += 1
				print(f"FAIL {name}: {type(exc).__name__}: {exc}")
	sys.exit(1 if failed else 0)
