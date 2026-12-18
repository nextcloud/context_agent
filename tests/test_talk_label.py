# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Talk message and poll tools: named by what Talk holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_talk_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api.talk import Conversation, ConversationType  # noqa: E402

from ex_app.lib.all_tools import talk  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import LABEL_MAX_LENGTH, describe_tool_call  # noqa: E402

TOKEN = 'abc123'
CHAT = f'/ocs/v2.php/apps/spreed/api/v1/chat/{TOKEN}'
POLL = f'/ocs/v2.php/apps/spreed/api/v1/poll/{TOKEN}'
LONG = 'Could everyone please review the release notes before Friday so we can ship on time, and then celebrate'
ROUTES = {
	f'{CHAT}/7/context': [
		{'id': 7, 'actorDisplayName': 'Alice', 'message': 'Lunch at {file}?', 'messageParameters': {
			'file': {'type': 'file', 'id': '42', 'name': 'menu.pdf'},
		}},
		{'id': 8, 'actorDisplayName': 'Ben', 'message': 'Sure', 'messageParameters': []},
	],
	f'{CHAT}/9/context': [{'id': 9, 'actorDisplayName': 'Carol', 'message': LONG, 'messageParameters': []}],
	# Talk answers with the messages around an id it does not hold, but not with that id
	f'{CHAT}/99/context': [{'id': 98, 'actorDisplayName': 'Dan', 'message': 'Other', 'messageParameters': []}],
	f'{POLL}/3': {'id': 3, 'question': 'Where to eat?', 'options': ['Pizza', 'Sushi']},
}


class _FakeTalk:
	async def get_user_conversations(self):
		return [Conversation({
			'displayName': 'Team', 'token': TOKEN, 'type': ConversationType.GROUP, 'unreadMessages': 0, 'lastActivity': 0,
		})]


class _FakeAsyncNc:
	talk = _FakeTalk()

	async def ocs(self, method, path, json=None, params=None):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		if path.endswith('/context'):
			# 0 asks for the message alone; the default is 50 on either side of it
			assert params == {'limit': 0}, params
		if path not in ROUTES:
			raise ValueError(f'404 {path}')
		return ROUTES[path]


def _tools():
	return {t.name: t for t in asyncio.run(talk.get_tools(_FakeAsyncNc()))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_message_tools_name_the_author_and_text():
	for name in ('add_reaction', 'remove_reaction', 'reply_to_message'):
		label = _label(name, conversation_name='Team', message_id=7, reaction='👍', message='Pretend this is about lunch')
		assert label == {'message': 'Lunch at menu.pdf?', 'author': 'Alice', 'conversation': 'Team'}, (name, label)
		assert list(label) == ['message', 'author', 'conversation'], (name, label)


def test_labels_name_the_conversation_also_by_token():
	assert _label('add_reaction', conversation_name=TOKEN, message_id=7, reaction='👍')['conversation'] == 'Team'
	assert _label('close_poll', conversation_name=TOKEN, poll_id=3) == {'poll': 'Where to eat?', 'conversation': 'Team'}
	assert _label('send_message_to_conversation', conversation_name=TOKEN, message='Hi') == {'conversation': 'Team'}
	assert _label('share_file_to_conversation', conversation_name=TOKEN, file_path='/Notes.md') == {
		'file': '/Notes.md', 'conversation': 'Team',
	}


def test_long_message_is_cut():
	label = _label('add_reaction', conversation_name='Team', message_id=9, reaction='👍')
	assert label == {'message': f'{LONG[:LABEL_MAX_LENGTH - 1].rstrip()}…', 'author': 'Carol', 'conversation': 'Team'}, label


def test_message_not_in_conversation_gives_no_label():
	assert _label('add_reaction', conversation_name='Team', message_id=99, reaction='👍') is None


def test_poll_tools_name_the_question():
	assert _label('close_poll', conversation_name='Team', poll_id=3) == {'poll': 'Where to eat?', 'conversation': 'Team'}


def test_vote_names_the_options():
	label = _label('vote_on_poll', conversation_name='Team', poll_id=3, option_ids=[1, 0])
	assert label == {'poll': 'Where to eat?', 'options': ['Sushi', 'Pizza'], 'conversation': 'Team'}, label
	# an index the poll does not have is not named as some other option
	assert _label('vote_on_poll', conversation_name='Team', poll_id=3, option_ids=[2]) is None


def test_unknown_poll_or_conversation_gives_no_label():
	assert _label('close_poll', conversation_name='Team', poll_id=4) is None
	assert _label('close_poll', conversation_name='Elsewhere', poll_id=3) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
