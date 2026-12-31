# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation labels of the Deck tools: named by what Deck holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_deck_card_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import deck  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

CARD = {'card': 'Fix login', 'stack': 'To do', 'board': 'Sprint 12'}
API = 'http://nc.test/index.php/apps/deck/api/v1.0'
BOARD = {
	'id': 5,
	'title': 'Sprint 12',
	'labels': [{'id': 4, 'title': 'Urgent'}],
	'owner': {'uid': 'olivia', 'displayname': 'Olivia Owner'},
	'acl': [{'id': 3, 'type': 0, 'participant': {'uid': 'bob', 'displayname': 'Bob Builder'}}],
}
ROUTES = {
	'/boards': [BOARD],
	'/boards/5': BOARD,
	'/boards/5/stacks': [
		{'id': 1, 'title': 'To do', 'boardId': 5, 'cards': [{'id': 10}, {'id': 20}]},
		{'id': 2, 'title': 'Done', 'boardId': 5},
	],
	'/boards/5/stacks/1': {'id': 1, 'title': 'To do', 'boardId': 5},
	'/boards/5/stacks/2': {'id': 2, 'title': 'Done', 'boardId': 5},
	'/boards/5/stacks/1/cards/10': {'id': 10, 'title': 'Fix login', 'stackId': 1},
	# card 20 lives in stack 2, whatever path it is asked for under
	'/boards/5/stacks/1/cards/20': {'id': 20, 'title': 'Elsewhere', 'stackId': 2},
	# stack 7 lives on board 6, whatever path it is asked for under
	'/boards/5/stacks/7': {'id': 7, 'title': 'Other board', 'boardId': 6},
}
# who the current user may find in the share dialogs' autocomplete
DIRECTORY = {'alice': 'Alice Liddell', 'alice2': 'Alice Other'}
looked_up = []
# the comments of card 10, newest first, on more than one page
COMMENTS = [
	{'id': str(number), 'message': f'Comment {number}', 'actorDisplayName': 'Bob Builder'}
	for number in range(250, 0, -1)
]


class _FakeResponse:
	reason_phrase = 'OK'

	def __init__(self, body):
		self._body = body
		self.status_code = 200 if body is not None else 404

	def json(self):
		return self._body if self._body is not None else {'message': 'not found'}


class _FakeAdapter:
	async def request(self, method, url, headers=None, json=None):
		assert method == 'GET', f'a label must not change anything, got {method} {url}'
		return _FakeResponse(ROUTES.get(url.removeprefix(API)))


async def _fake_ocs(method, path, params=None, **kwargs):
	assert method == 'GET', f'a label must not change anything, got {method} {path}'
	if path == '/ocs/v2.php/apps/deck/api/v1.0/cards/10/comments':
		return COMMENTS[params['offset']:params['offset'] + params['limit']]
	# the user API only answers admins about other accounts, so labels must not rely on it
	assert path == '/ocs/v2.php/core/autocomplete/get', path
	looked_up.append(params['search'])
	return [{'id': uid, 'label': name} for uid, name in DIRECTORY.items() if params['search'] in uid]


def _tools():
	deck._card_radii.clear()

	class _Nc(SimpleNamespace):
		@property
		def user(self):
			async def _user():
				return 'deck-label-test'

			return _user()

	nc = _Nc(
		app_cfg=SimpleNamespace(endpoint='http://nc.test'),
		_session=SimpleNamespace(adapter=_FakeAdapter()),
		ocs=_fake_ocs,
	)
	return {t.name: t for t in asyncio.run(deck.get_tools(nc))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_card_tools_name_the_card_stack_and_board():
	for name in ('delete_card', 'update_card', 'archive_card', 'unarchive_card'):
		label = _label(name, board_id=5, stack_id=1, card_id=10, title='Something else')
		assert label == CARD, (name, label)
		# most specific first
		assert list(label) == ['card', 'stack', 'board'], (name, label)


def test_move_names_the_stack_the_card_goes_to():
	label = _label('move_card', board_id=5, stack_id=1, card_id=10, target_stack_id=2)
	assert label == {**CARD, 'target_stack': 'Done'}, label
	# a target stack of another board is not named as if it were on this one
	assert _label('move_card', board_id=5, stack_id=1, card_id=10, target_stack_id=7) is None


def test_card_label_tools_name_the_board_label():
	for name in ('add_card_label', 'remove_card_label'):
		label = _label(name, board_id=5, stack_id=1, card_id=10, label_id=4)
		assert label == {**CARD, 'card_label': 'Urgent'}, (name, label)
	assert _label('add_card_label', board_id=5, stack_id=1, card_id=10, label_id=99) is None


def test_assignment_tools_name_the_user():
	for name in ('assign_card_to_user', 'unassign_user_from_card'):
		label = _label(name, board_id=5, stack_id=1, card_id=10, user_id='alice')
		assert label == {**CARD, 'user': 'Alice Liddell'}, (name, label)
	label = _label('assign_card_to_user', board_id=5, stack_id=1, card_id=10, user_id='carol')
	assert label == {**CARD, 'user': 'carol'}, label


def test_board_members_are_named_by_the_board_itself():
	looked_up.clear()
	assert _label('assign_card_to_user', board_id=5, stack_id=1, card_id=10, user_id='bob') == {**CARD, 'user': 'Bob Builder'}
	assert _label('assign_card_to_user', board_id=5, stack_id=1, card_id=10, user_id='olivia') == {**CARD, 'user': 'Olivia Owner'}
	assert looked_up == []


def test_ids_that_do_not_belong_together_give_no_label():
	assert _label('delete_card', board_id=5, stack_id=1, card_id=20) is None


def test_unknown_card_gives_no_label():
	assert _label('delete_card', board_id=5, stack_id=1, card_id=99) is None


def test_create_tools_name_where_the_new_item_goes():
	assert _label('create_stack', board_id=5, title='Something else') == {'board': 'Sprint 12'}
	label = _label('add_card', board_id=5, stack_id=1, title='Something else')
	assert label == {'stack': 'To do', 'board': 'Sprint 12'}, label


def test_stack_tools_name_the_current_stack():
	for name in ('rename_stack', 'delete_stack'):
		label = _label(name, board_id=5, stack_id=1, title='Something else')
		assert label == {'stack': 'To do', 'board': 'Sprint 12'}, (name, label)


def test_stack_on_another_board_gives_no_label():
	for name in ('add_card', 'rename_stack', 'delete_stack'):
		assert _label(name, board_id=5, stack_id=7, title='x') is None, name


def test_unknown_board_gives_no_label():
	assert _label('create_stack', board_id=9, title='x') is None
	assert _label('share_board', board_id=9, user_id='alice') is None


def test_share_tools_name_the_board_and_the_user():
	# Bob is on the board's list, Alice is looked up, and an unknown account keeps its id.
	assert _label('unshare_board', board_id=5, user_id='bob') == {'board': 'Sprint 12', 'user': 'Bob Builder'}
	assert _label('share_board', board_id=5, user_id='alice') == {'board': 'Sprint 12', 'user': 'Alice Liddell'}
	assert _label('share_board', board_id=5, user_id='carol') == {'board': 'Sprint 12', 'user': 'carol'}


def test_comment_tools_name_the_comment_and_its_card():
	for name in ('update_card_comment', 'delete_card_comment'):
		label = _label(name, card_id=10, comment_id=249, message='Something else')
		assert label == {'comment': 'Comment 249', **CARD}, (name, label)
		assert list(label) == ['comment', 'card', 'stack', 'board'], (name, label)


def test_a_comment_is_found_on_a_later_page():
	assert _label('delete_card_comment', card_id=10, comment_id=3) == {'comment': 'Comment 3', **CARD}


def test_a_new_comment_names_the_card_and_what_it_answers():
	assert _label('add_card_comment', card_id=10, message='Hi') == CARD
	label = _label('add_card_comment', card_id=10, message='Hi', parent_id=7)
	assert label == {'comment': 'Comment 7', 'author': 'Bob Builder', **CARD}, label


def test_a_card_that_was_just_moved_is_named_in_its_new_stack():
	tool = _tools()['add_card_comment']
	moved = {
		'/boards/5/stacks': [
			{'id': 1, 'title': 'To do', 'boardId': 5},
			{'id': 2, 'title': 'Done', 'boardId': 5, 'cards': [{'id': 10}]},
		],
		# Deck finds the card by its id, whatever stack it is asked for under
		'/boards/5/stacks/1/cards/10': {'id': 10, 'title': 'Fix login', 'stackId': 2},
		'/boards/5/stacks/2/cards/10': {'id': 10, 'title': 'Fix login', 'stackId': 2},
	}

	async def run():
		before = await describe_tool_call(tool, {'card_id': 10, 'message': 'Hi'})
		with mock.patch.dict(ROUTES, moved):
			return before, await describe_tool_call(tool, {'card_id': 10, 'message': 'Hi'})

	assert asyncio.run(run()) == (CARD, {**CARD, 'stack': 'Done'})


def test_unknown_comment_or_card_gives_no_label():
	assert _label('delete_card_comment', card_id=10, comment_id=999) is None
	assert _label('add_card_comment', card_id=99, message='Hi') is None
	# the card has left the stack it was listed in
	assert _label('add_card_comment', card_id=20, message='Hi') is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
