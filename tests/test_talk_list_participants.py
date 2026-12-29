# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_participants: reads the participants of a conversation and keeps only what the model needs.

Run standalone:

	PYTHONPATH=. python tests/test_talk_list_participants.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api.talk import Conversation, ConversationType  # noqa: E402

from ex_app.lib.all_tools import talk  # noqa: E402
from ex_app.lib.context_window import truncate_text  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	ImpulseRadius,
	Reversibility,
	classify_reversibility,
	classify_tool_call,
)

TOKEN = 'abc123'
PARTICIPANTS = f'/ocs/v2.php/apps/spreed/api/v4/room/{TOKEN}/participants'
EMAIL_HASH = hashlib.sha256(b'x@example.org').hexdigest()
RAW = [
	{
		'attendeeId': 1, 'actorType': 'users', 'actorId': 'alice', 'displayName': 'Alice', 'participantType': 1,
		'inCall': 7, 'lastPing': 1766000000, 'sessionIds': ['s1'], 'permissions': 254, 'attendeePermissions': 0,
		'status': 'online', 'statusMessage': 'Reviewing the release', 'statusIcon': '📝',
	},
	{
		'attendeeId': 2, 'actorType': 'users', 'actorId': 'ben', 'displayName': 'Ben', 'participantType': 3,
		'inCall': 0, 'lastPing': 0, 'sessionIds': [], 'status': 'offline', 'statusMessage': None,
	},
	{'attendeeId': 3, 'actorType': 'groups', 'actorId': 'marketing', 'displayName': 'Marketing', 'participantType': 3, 'inCall': 0},
	# Invited by email and no name set yet: Talk gives moderators the address in invitedActorId only
	{
		'attendeeId': 4, 'actorType': 'emails', 'actorId': EMAIL_HASH, 'displayName': '', 'invitedActorId': 'x@example.org',
		'participantType': 4, 'inCall': 0,
	},
	{'attendeeId': 5, 'actorType': 'federated_users', 'actorId': 'dana@other.cloud', 'displayName': 'Dana', 'participantType': 99, 'inCall': 1},
]


class _FakeTalk:
	async def get_user_conversations(self):
		return [Conversation({
			'displayName': 'Team', 'token': TOKEN, 'type': ConversationType.GROUP, 'unreadMessages': 0, 'lastActivity': 0,
		})]


class _FakeAsyncNc:
	talk = _FakeTalk()

	def __init__(self):
		self.calls = []

	async def ocs(self, method, path, json=None, params=None):
		self.calls.append((method, path, params))
		if (method, path) != ('GET', PARTICIPANTS):
			raise ValueError(f'404 {method} {path}')
		return RAW


def _run(conversation_name):
	nc = _FakeAsyncNc()
	tools = {t.name: t for t in asyncio.run(talk.get_tools(nc))}
	result = asyncio.run(tools['list_participants'].ainvoke({'conversation_name': conversation_name}))
	return json.loads(result), nc.calls


def _by_name(participants):
	return {p['name']: p for p in participants}


def test_lists_participants_with_role_call_and_status():
	participants, calls = _run('Team')
	assert calls == [('GET', PARTICIPANTS, {'includeStatus': 'true'})], calls
	by_name = _by_name(participants)
	assert by_name['Alice'] == {
		'name': 'Alice', 'actor_type': 'users', 'actor_id': 'alice', 'role': 'owner', 'in_call': True,
		'status': 'online', 'status_message': 'Reviewing the release',
	}
	# A missing status message is left out rather than sent as null
	assert by_name['Ben'] == {'name': 'Ben', 'actor_type': 'users', 'actor_id': 'ben', 'role': 'user', 'in_call': False, 'status': 'offline'}


def test_keeps_groups_and_outside_participants_and_unknown_roles():
	by_name = _by_name(_run('Team')[0])
	assert (by_name['Marketing']['actor_type'], by_name['Marketing']['role']) == ('groups', 'user')
	assert (by_name['x@example.org']['actor_type'], by_name['x@example.org']['role']) == ('emails', 'guest')
	assert (by_name['Dana']['actor_type'], by_name['Dana']['role']) == ('federated_users', 'unknown')
	assert by_name['Dana']['in_call'] is True


def test_email_guest_without_a_name_is_named_by_the_address():
	guest = next(p for p in RAW if p['actorType'] == 'emails')
	summary = talk.participant_summary(guest)
	assert (summary['name'], summary['actor_id']) == ('x@example.org', EMAIL_HASH), summary
	# A name the guest has set wins
	assert talk.participant_summary({**guest, 'displayName': 'Xenia'})['name'] == 'Xenia'
	# Talk leaves the address out for users who are not moderators
	hidden = {k: v for k, v in guest.items() if k != 'invitedActorId'}
	assert talk.participant_summary(hidden)['name'] == ''


def test_in_call_first_then_online_then_talks_order():
	participants, _ = _run('Team')
	# Dana is in the call but has no status; Ben is offline; the group and the email guest have no status
	assert [p['name'] for p in participants] == ['Alice', 'Dana', 'Ben', 'Marketing', 'x@example.org']
	online = [{'displayName': 'Erin', 'actorType': 'users', 'actorId': 'erin', 'participantType': 3, 'inCall': 0, 'status': 'online'}]
	assert talk.participant_order(talk.participant_summary(online[0])) == (True, False)


def test_people_in_the_call_survive_shortening_in_a_large_room():
	# A long list is shortened in its middle before the model sees it, and Talk lists those in the call
	# in the middle here: in Talk's order they would be the ones left out
	def users(start, end):
		return [
			{'actorType': 'users', 'actorId': f'u{i}', 'displayName': f'User {i}', 'participantType': 3, 'inCall': 0, 'status': 'offline'}
			for i in range(start, end)
		]
	callers = [
		{'actorType': 'users', 'actorId': f'c{i}', 'displayName': f'Caller {i}', 'participantType': 3, 'inCall': 3, 'status': 'online'}
		for i in range(3)
	]
	raw = users(0, 250) + callers + users(250, 500)
	nc = _FakeAsyncNc()
	nc.ocs = _answer(raw)
	tools = {t.name: t for t in asyncio.run(talk.get_tools(nc))}
	result = asyncio.run(tools['list_participants'].ainvoke({'conversation_name': 'Team'}))
	shortened = json.loads(truncate_text(result, 4000, 'list_participants'))
	names = [p['name'] for p in shortened if isinstance(p, dict)]
	assert names[:3] == ['Caller 0', 'Caller 1', 'Caller 2'], names[:5]
	assert any(isinstance(p, str) and 'omitted' in p for p in shortened), 'expected the list to be shortened'


def _answer(raw):
	async def ocs(method, path, json=None, params=None):
		return raw
	return ocs


def test_accepts_the_token_as_conversation_name():
	participants, calls = _run(TOKEN)
	assert len(participants) == len(RAW)
	assert calls[0][1] == PARTICIPANTS


def test_unknown_conversation_fails_without_a_request():
	nc = _FakeAsyncNc()
	tools = {t.name: t for t in asyncio.run(talk.get_tools(nc))}
	try:
		asyncio.run(tools['list_participants'].ainvoke({'conversation_name': 'Nope'}))
	except ValueError as e:
		assert 'No conversation named "Nope"' in str(e), e
	else:
		raise AssertionError('expected a ValueError for an unknown conversation')
	assert nc.calls == []


def test_is_a_self_read():
	tool = {t.name: t for t in asyncio.run(talk.get_tools(_FakeAsyncNc()))}['list_participants']
	assert asyncio.run(classify_tool_call(tool, {'conversation_name': 'Team'})) == ImpulseRadius.SELF
	assert asyncio.run(classify_reversibility(tool, {'conversation_name': 'Team'})) == Reversibility.REVERSIBLE


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
