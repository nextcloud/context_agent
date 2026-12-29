# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_threads: the threads of a conversation, who started them with what, and the latest reply.

Run standalone:

	PYTHONPATH=. python tests/test_talk_list_threads.py

or via pytest when available. The network layer is stubbed with fakes; the thread data has the shape
Talk 25 answers /chat/{token}/threads/recent with.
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
THREADS = f'/ocs/v2.php/apps/spreed/api/v1/chat/{TOKEN}/threads/recent'
# 2026-12-28 10:15 UTC, 11:15 in Berlin
REPLIED_AT = int(datetime(2026, 12, 28, 10, 15, tzinfo=timezone.utc).timestamp())
_users = itertools.count()


def _message(message_id, actor_id, name, text, timestamp=REPLIED_AT, parameters=None):
	return {
		'id': message_id, 'actorType': 'users', 'actorId': actor_id, 'actorDisplayName': name, 'timestamp': timestamp,
		'message': text, 'messageParameters': parameters if parameters is not None else [], 'isThread': True,
	}


RECENT = [
	{
		'thread': {'id': 86, 'roomToken': TOKEN, 'lastMessageId': 88, 'numReplies': 1, 'lastActivity': REPLIED_AT, 'title': 'Launch checklist'},
		'attendee': {'notificationLevel': 0},
		'first': _message(86, 'testuser', 'Test User', 'Here is the list for {mention-user1}', REPLIED_AT - 60, {
			'mention-user1': {'type': 'user', 'id': 'alice', 'name': 'Alice'},
		}),
		'last': _message(88, 'me', 'Me', 'Good to know!'),
	},
	{
		# No replies yet: Talk gives the first message as the last one too
		'thread': {'id': 83, 'roomToken': TOKEN, 'lastMessageId': 83, 'numReplies': 0, 'lastActivity': REPLIED_AT - 3600, 'title': 'Logo redesign'},
		'attendee': {'notificationLevel': 0},
		'first': _message(83, 'me', 'Me', 'Here are the first drafts', REPLIED_AT - 3600),
		'last': _message(83, 'me', 'Me', 'Here are the first drafts', REPLIED_AT - 3600),
	},
	{
		# The message the thread started from has expired: Talk sends none
		'thread': {'id': 70, 'roomToken': TOKEN, 'lastMessageId': 72, 'numReplies': 2, 'lastActivity': REPLIED_AT - 7200, 'title': 'Old topic'},
		'attendee': {'notificationLevel': 0},
		'first': None,
		'last': _message(72, 'bob', 'Bob', 'Still relevant?', REPLIED_AT - 7200),
	},
]


class _FakeTalk:
	async def get_user_conversations(self):
		return [Conversation({
			'displayName': 'Design', 'token': TOKEN, 'type': ConversationType.GROUP, 'unreadMessages': 0, 'lastActivity': 0,
		})]


class _FakeAsyncNc:
	talk = _FakeTalk()

	def __init__(self, threads=RECENT, profile_timezone='Europe/Berlin', error_status=None):
		# A user per instance, so the per-user timezone cache does not carry over between tests
		self.user_id = f'threads-test-{next(_users)}'
		self.threads = threads
		self.profile_timezone = profile_timezone
		self.error_status = error_status
		self.calls = []

	@property
	def user(self):
		async def _user():
			return self.user_id
		return _user()

	async def ocs(self, method, path, json=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': self.profile_timezone}
		self.calls.append((method, path, params))
		if (method, path) != ('GET', THREADS):
			raise AssertionError(f'unexpected OCS call {method} {path}')
		if self.error_status:
			# nc_py_api raises its base exception for an HTTP 404, not NextcloudExceptionNotFound
			raise NextcloudException(self.error_status)
		# Messages by the user: the fake data calls them 'me'
		return [_as_user(t, self.user_id) for t in self.threads]


def _as_user(info, user_id):
	info = json.loads(json.dumps(info))
	for key in ('first', 'last'):
		if info.get(key) and info[key]['actorId'] == 'me':
			info[key]['actorId'] = user_id
	return info


def _tool(nc):
	return {t.name: t for t in asyncio.run(talk.get_tools(nc))}['list_threads']


def _run(nc=None, **args):
	nc = nc or _FakeAsyncNc()
	result = asyncio.run(_tool(nc).ainvoke({'conversation_name': 'Design', **args}))
	return json.loads(result), nc


def test_lists_threads_with_first_message_and_last_reply():
	result, nc = _run()
	assert result['conversation'] == 'Design'
	assert result['you_are'] == nc.user_id
	assert nc.calls == [('GET', THREADS, {'limit': 25})], nc.calls
	assert result['threads'][0] == {
		'thread_id': 86, 'title': 'Launch checklist', 'replies': 1, 'last_activity': '2026-12-28T11:15+01:00',
		'started_by': 'Test User', 'started_by_you': False,
		# Mentions read as the user sees them
		'first_message': 'Here is the list for @Alice',
		'last_reply': {'actor': 'Me', 'by_you': True, 'message': 'Good to know!', 'sent_at': '2026-12-28T11:15+01:00'},
	}


def test_thread_without_replies_has_no_last_reply():
	thread = _run()[0]['threads'][1]
	assert thread['title'] == 'Logo redesign'
	assert thread['replies'] == 0
	assert thread['started_by_you'] is True
	assert 'last_reply' not in thread, thread


def test_thread_whose_first_message_has_expired():
	thread = _run()[0]['threads'][2]
	assert (thread['started_by'], thread['started_by_you'], thread['first_message']) == (None, False, None)
	assert thread['last_reply']['actor'] == 'Bob'


def _deleted(message):
	# How Talk sends a deleted message: same id and author, a notice as text, deleted: true
	return {**message, 'message': 'Message deleted by {actor}', 'messageType': 'comment_deleted', 'deleted': True,
		'messageParameters': {'actor': {'type': 'user', 'id': 'carol', 'name': 'Carol'}}}


def test_deleted_first_message_has_no_text_but_keeps_its_author():
	deleted = [{**RECENT[0], 'first': _deleted(RECENT[0]['first'])}]
	thread = _run(_FakeAsyncNc(threads=deleted))[0]['threads'][0]
	assert thread['first_message'] is None, thread
	# The author is who wrote it, not Carol who deleted it
	assert thread['started_by'] == 'Test User'
	assert thread['last_reply']['message'] == 'Good to know!'
	assert 'deleted' not in thread['last_reply']


def test_deleted_last_reply_is_marked_without_the_notice():
	deleted = [{**RECENT[0], 'last': _deleted(RECENT[0]['last'])}]
	thread = _run(_FakeAsyncNc(threads=deleted))[0]['threads'][0]
	assert thread['last_reply'] == {
		'actor': 'Me', 'by_you': True, 'message': None, 'sent_at': '2026-12-28T11:15+01:00', 'deleted': True,
	}, thread
	assert thread['first_message'] == 'Here is the list for @Alice'


def test_times_in_utc_without_a_profile_timezone():
	result, _ = _run(_FakeAsyncNc(profile_timezone=None))
	assert result['threads'][0]['last_activity'] == '2026-12-28T10:15+00:00'


def test_limit_is_kept_within_talks_range():
	for asked, sent in ((0, 1), (10, 10), (500, 50)):
		_, nc = _run(limit=asked)
		assert nc.calls[0][2] == {'limit': sent}, (asked, nc.calls)


def test_no_threads():
	result, _ = _run(_FakeAsyncNc(threads=[]))
	assert result['threads'] == []


def test_missing_threads_route_gives_a_clear_error():
	try:
		_run(_FakeAsyncNc(error_status=404))
	except ValueError as e:
		assert 'may not support threads' in str(e), e
	else:
		raise AssertionError('expected a ValueError when Talk has no threads route')


def test_other_errors_are_not_taken_for_missing_threads():
	try:
		_run(_FakeAsyncNc(error_status=500))
	except NextcloudException as e:
		assert e.status_code == 500
	else:
		raise AssertionError('expected the NextcloudException')


def test_unknown_conversation_fails_without_a_request():
	nc = _FakeAsyncNc()
	try:
		asyncio.run(_tool(nc).ainvoke({'conversation_name': 'Nope'}))
	except ValueError as e:
		assert 'No conversation named "Nope"' in str(e), e
	else:
		raise AssertionError('expected a ValueError for an unknown conversation')
	assert nc.calls == []


def test_is_a_self_read():
	tool = _tool(_FakeAsyncNc())
	assert asyncio.run(classify_tool_call(tool, {'conversation_name': 'Design'})) == ImpulseRadius.SELF
	assert asyncio.run(classify_reversibility(tool, {'conversation_name': 'Design'})) == Reversibility.REVERSIBLE


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
