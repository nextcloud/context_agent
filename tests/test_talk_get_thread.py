# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""get_thread: the first message and the replies of one thread, and paging through them.

Run standalone:

	PYTHONPATH=. python tests/test_talk_get_thread.py

or via pytest when available. The network layer is stubbed with fakes; the data has the shape Talk 25 answers with.
"""
import asyncio
import itertools
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api import NextcloudException  # noqa: E402
from nc_py_api.talk import Conversation, ConversationType  # noqa: E402

from ex_app.lib.all_tools import talk  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	ImpulseRadius,
	Reversibility,
	classify_reversibility,
	classify_tool_call,
)

TOKEN = 'abc123'
CHAT = f'/ocs/v2.php/apps/spreed/api/v1/chat/{TOKEN}'
# 2026-12-28 10:15 UTC, 11:15 in Berlin
STARTED_AT = int(datetime(2026, 12, 28, 10, 15, tzinfo=timezone.utc).timestamp())
THREAD = 86
_users = itertools.count()


def _message(message_id, actor_id, text, thread_id=THREAD, parent=None, **extra):
	message = {
		'id': message_id, 'actorType': 'users', 'actorId': actor_id, 'actorDisplayName': actor_id.title(),
		'timestamp': STARTED_AT + message_id - THREAD, 'message': text, 'messageParameters': [], 'systemMessage': '',
		'isReplyable': True, 'reactions': {}, 'threadId': thread_id, **extra,
	}
	if parent:
		message['parent'] = {k: v for k, v in parent.items() if k != 'parent'}
	return message


# The user of the tests starts the thread, so a wrong reply_to_you shows
FIRST = _message(86, 'me', 'Here is the list')
CREATED = _message(87, 'me', 'You created thread {title}', parent=FIRST, systemMessage='thread_created')
PLAIN = _message(88, 'alice', 'Launch on March 12?', parent=FIRST)
MINE = _message(91, 'me', 'March 19 is better', parent=FIRST)
QUOTE = _message(93, 'bob', 'Fine for me', parent=MINE)
MESSAGES = [
	FIRST, CREATED, PLAIN,
	_message(90, 'bob', 'Blue logo', thread_id=83),
	MINE,
	_message(92, 'alice', 'Lunch?', thread_id=92),
	QUOTE,
]


class _Response:
	def __init__(self, status_code, data=None, last_given=None):
		self.status_code = status_code
		self._data = data
		self.headers = {'X-Chat-Last-Given': str(last_given)} if last_given is not None else {}

	def json(self):
		return {'ocs': {'data': self._data}}


class _AppCfg:
	endpoint = 'http://nc'


class _FakeTalk:
	def __init__(self, remote_server):
		self.remote_server = remote_server

	async def get_user_conversations(self):
		data = {'displayName': 'Design', 'token': TOKEN, 'type': ConversationType.GROUP, 'unreadMessages': 0, 'lastActivity': 0}
		if self.remote_server:
			data['remoteServer'] = self.remote_server
		return [Conversation(data)]


class _FakeAsyncNc:
	def __init__(self, messages=MESSAGES, first=FIRST, remote_server=None, error_status=404):
		# A user per instance, so the per-user timezone cache does not carry over between tests
		self.user_id = f'thread-test-{next(_users)}'
		self.messages = self._as_user(messages)
		self.first = self._as_user(first)
		self.talk = _FakeTalk(remote_server)
		self.app_cfg = _AppCfg()
		self.error_status = error_status
		self.requests = []

	def _as_user(self, data):
		return json.loads(json.dumps(data).replace('"actorId": "me"', f'"actorId": "{self.user_id}"'))

	@property
	def user(self):
		async def _user():
			return self.user_id
		return _user()

	async def ocs(self, method, path, json=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': 'Europe/Berlin'}
		self.requests.append(path)
		if (method, path) != ('GET', f'{CHAT}/threads/{THREAD}'):
			# nc_py_api raises its base exception for an HTTP 404, not NextcloudExceptionNotFound
			raise NextcloudException(self.error_status)
		replies = [m for m in self.messages if m['threadId'] == THREAD and m['id'] != THREAD and not m['systemMessage']]
		return {'thread': {'id': THREAD, 'title': 'Launch checklist', 'numReplies': len(replies)}, 'first': self.first, 'last': None}

	def history(self, url, params):
		"""Like Talk: messages of the thread older than lastKnownMessageId, newest first, 304 when there are none."""
		assert url == f'http://nc{CHAT}', url
		assert params['lookIntoFuture'] == 0
		assert params['noStatusUpdate'] == 1
		self.requests.append(params)
		last_known = params.get('lastKnownMessageId')
		found = [
			m for m in self.messages
			if ('threadId' not in params or m['threadId'] == params['threadId']) and (last_known is None or m['id'] < last_known)
		]
		page = sorted(found, key=lambda m: m['id'], reverse=True)[:params['limit']]
		return _Response(200, page, page[-1]['id']) if page else _Response(304)


async def _fake_nc_request(nc, method, url, params=None, headers=None, **kwargs):
	assert method == 'GET'
	return nc.history(url, params)


def _tool(nc):
	return {t.name: t for t in asyncio.run(talk.get_tools(nc))}['get_thread']


def _run(nc=None, **args):
	nc = nc or _FakeAsyncNc()
	real_request, talk.nc_request = talk.nc_request, _fake_nc_request
	try:
		return json.loads(asyncio.run(_tool(nc).ainvoke({'conversation_name': 'Design', 'thread_id': THREAD, **args}))), nc
	finally:
		talk.nc_request = real_request


def _error(nc, **args):
	try:
		_run(nc, **args)
	except ValueError as e:
		return str(e)
	raise AssertionError('expected a ValueError')


def _ids(result):
	return [m['id'] for m in result['replies']]


def test_reads_only_the_replies_of_the_thread():
	result, nc = _run()
	assert (result['conversation'], result['you_are']) == ('Design', nc.user_id)
	assert (result['thread_id'], result['title'], result['reply_count']) == (86, 'Launch checklist', 3)
	assert (result['first_message']['id'], result['first_message']['message']) == (86, 'Here is the list')
	assert result['first_message']['sent_at'] == '2026-12-28T11:15:00+01:00'
	# No other thread, no main chat, no "created thread" notice, and the first message only once
	assert _ids(result) == [93, 91, 88]
	assert result['truncated'] is False
	assert 'next_before_id' not in result


def test_only_a_quote_counts_as_a_reply():
	result, _ = _run()
	quote, mine, plain = result['replies']
	# Talk gives the user's first message as the parent of a message that quotes nothing
	assert (plain['reply_to'], plain['reply_to_you']) == (None, False), plain
	assert (quote['reply_to'], quote['reply_to_you']) == ('Me', True), quote
	assert (mine['by_you'], plain['by_you']) == (True, False)


def test_pages_to_the_oldest_reply():
	first_page, nc = _run(n_replies=2)
	assert _ids(first_page) == [93, 91]
	assert (first_page['truncated'], first_page['next_before_id']) == (True, 91)
	second_page, _ = _run(nc, n_replies=2, before_id=91)
	assert _ids(second_page) == [88]
	assert second_page['truncated'] is False


def test_not_truncated_when_only_the_first_message_is_left():
	result, _ = _run(n_replies=3)
	assert _ids(result) == [93, 91, 88]
	assert result['truncated'] is False, result


def test_reads_past_one_page_of_talk():
	messages = [FIRST, *(_message(100 + i, 'alice', f'reply {i}', parent=FIRST) for i in range(250))]
	result, nc = _run(_FakeAsyncNc(messages=messages), n_replies=1000)
	assert len(result['replies']) == 200
	older, _ = _run(nc, n_replies=200, before_id=result['next_before_id'])
	assert _ids(result) + _ids(older) == list(range(349, 99, -1))
	assert older['truncated'] is False


def test_n_replies_is_at_least_one():
	assert _ids(_run(n_replies=0)[0]) == [93]


def test_deleted_messages_have_no_text():
	notice = {'message': 'Message deleted by {actor}', 'deleted': True}
	first = {**FIRST, **notice}
	result, _ = _run(_FakeAsyncNc(messages=[first, {**PLAIN, **notice}], first=first))
	for entry, actor in ((result['first_message'], 'Me'), (result['replies'][0], 'Alice')):
		assert (entry['message'], entry['deleted'], entry['actor']) == (None, True, actor), entry


def test_first_message_has_expired():
	result, _ = _run(_FakeAsyncNc(messages=MESSAGES[1:], first=None))
	assert result['first_message'] is None
	assert _ids(result) == [93, 91, 88]


def test_unknown_thread_points_to_list_threads():
	nc = _FakeAsyncNc()
	assert 'list_threads' in _error(nc, thread_id=999)
	assert nc.requests == [f'{CHAT}/threads/999'], nc.requests


def test_other_errors_are_not_taken_for_a_missing_thread():
	try:
		_run(_FakeAsyncNc(error_status=500), thread_id=999)
	except NextcloudException as e:
		assert e.status_code == 500
	else:
		raise AssertionError('expected the NextcloudException')


def test_federated_conversation_is_refused():
	# Talk would ignore the thread and answer with every message of the conversation
	nc = _FakeAsyncNc(remote_server='https://other.example')
	assert 'another server' in _error(nc)
	assert nc.requests == []


def test_is_a_self_read():
	tool = _tool(_FakeAsyncNc())
	args = {'conversation_name': 'Design', 'thread_id': THREAD}
	assert asyncio.run(classify_tool_call(tool, args)) == ImpulseRadius.SELF
	assert asyncio.run(classify_reversibility(tool, args)) == Reversibility.REVERSIBLE


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
