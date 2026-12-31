# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""mark_conversation_read_or_unread: what is asked of Talk, and when it is left alone.

Run standalone:

	PYTHONPATH=. python tests/test_talk_mark_conversation_read.py

or via pytest when available. The network layer is stubbed with a fake that moves the marker like Talk 25.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api.talk import (  # noqa: E402
	AttendeePermissions,
	Conversation,
	ConversationType,
	ParticipantType,
	WebinarLobbyStates,
)

from ex_app.lib.all_tools import talk  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	ImpulseRadius,
	Reversibility,
	classify_reversibility,
	classify_tool_call,
	describe_tool_call,
)

TOKEN = 'abc123'
NAME = 'mark_conversation_read_or_unread'


class _FakeNc:
	"""A user with one conversation; messages is how many it has, unread how many of them are"""

	def __init__(self, unread=0, messages=10, lobby=False, role=ParticipantType.USER, permissions=AttendeePermissions.DEFAULT):
		self.unread = unread
		self.messages = messages
		self.room = {
			'lobbyState': WebinarLobbyStates.NON_MODERATORS if lobby else WebinarLobbyStates.NO_LOBBY,
			'participantType': role,
			'permissions': permissions,
		}
		self.calls = []
		self.talk = self

	async def get_user_conversations(self):
		return [Conversation({
			'displayName': 'Design', 'token': TOKEN, 'type': ConversationType.GROUP,
			'unreadMessages': self.unread, 'lastActivity': 0, **self.room,
		})]

	async def ocs(self, method, path):
		self.calls.append(method)
		assert path == f'/ocs/v2.php/apps/spreed/api/v1/chat/{TOKEN}/read', path
		# Talk sets the marker before the last message, also when it was further back
		self.unread = {'POST': 0, 'DELETE': min(1, self.messages)}[method]
		return {'token': TOKEN, 'unreadMessages': self.unread}


def _tool(nc):
	return next(t for t in asyncio.run(talk.get_tools(nc)) if t.name == NAME)


def _mark(nc, mark_as, name='Design'):
	return json.loads(asyncio.run(_tool(nc).ainvoke({'conversation_name': name, 'mark_as': mark_as})))


def test_mark_as_read():
	nc = _FakeNc(unread=7)
	assert _mark(nc, 'read') == {'conversation': 'Design', 'unread_messages': 0}
	assert nc.calls == ['POST']


def test_mark_as_read_also_without_unread_messages():
	# It still clears the notifications about mentions
	nc = _FakeNc()
	_mark(nc, 'read')
	assert nc.calls == ['POST']


def test_mark_as_unread_by_token():
	nc = _FakeNc()
	assert _mark(nc, 'unread', TOKEN) == {'conversation': 'Design', 'unread_messages': 1}
	assert nc.calls == ['DELETE']


def test_unread_messages_are_not_lost_by_marking_as_unread():
	nc = _FakeNc(unread=7)
	result = _mark(nc, 'unread')
	assert result['unread_messages'] == 7 and 'nothing was changed' in result['note'], result
	assert nc.calls == [] and nc.unread == 7


def test_conversation_without_messages_cannot_be_unread():
	result = _mark(_FakeNc(messages=0), 'unread')
	assert result['unread_messages'] == 0 and 'no message' in result['note'], result


def test_nothing_is_changed_while_the_user_waits_in_the_lobby():
	# Talk reports no unread messages there, however many there are
	for mark_as in ('read', 'unread'):
		nc = _FakeNc(lobby=True)
		try:
			_mark(nc, mark_as)
		except ValueError as e:
			assert 'lobby' in str(e), e
		else:
			raise AssertionError('expected an error')
		assert nc.calls == []


def test_lobby_does_not_stop_those_who_can_pass_it():
	for allowed in (
		{'role': ParticipantType.OWNER}, {'role': ParticipantType.MODERATOR}, {'role': ParticipantType.GUEST_MODERATOR},
		{'permissions': AttendeePermissions.CUSTOM | AttendeePermissions.IGNORE},
	):
		nc = _FakeNc(lobby=True, **allowed)
		_mark(nc, 'read')
		assert nc.calls == ['POST'], allowed


def test_other_values_and_unknown_conversations_are_refused():
	for name, mark_as in (('Design', 'done'), ('Marketing', 'read')):
		nc = _FakeNc()
		try:
			_mark(nc, mark_as, name)
		except ValueError:
			assert nc.calls == []
		else:
			raise AssertionError('expected an error')


def test_classification_and_label():
	tool, args = _tool(_FakeNc()), {'conversation_name': TOKEN, 'mark_as': 'read'}
	assert asyncio.run(classify_tool_call(tool, args)) == ImpulseRadius.SELF
	# Marking as unread again only brings back the last message
	assert asyncio.run(classify_reversibility(tool, args)) == Reversibility.IRREVERSIBLE
	assert asyncio.run(classify_reversibility(tool, {**args, 'mark_as': 'unread'})) == Reversibility.REVERSIBLE
	assert asyncio.run(describe_tool_call(tool, args)) == {'conversation': 'Design'}


if __name__ == '__main__':
	for test_name, test in list(globals().items()):
		if test_name.startswith('test_'):
			test()
			print('ok', test_name)
	print('PASS')
