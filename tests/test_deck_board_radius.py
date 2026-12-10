# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How far a write to a Deck board reaches, read off the board's access control list.

Run standalone:

	PYTHONPATH=. python tests/test_deck_board_radius.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import deck  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, get_impulse_hook  # noqa: E402

USER, GROUP, FEDERATED_USER, TEAM = 0, 1, 6, 7

_user_counter = 0


def _board(*participant_types):
	return {
		'id': 5,
		'title': 'Board',
		'deletedAt': 0,
		'acl': [{'participant': {'uid': f'p{i}'}, 'type': t} for i, t in enumerate(participant_types)],
	}


class _FakeResponse:
	status_code = 200
	reason_phrase = 'OK'

	def __init__(self, body):
		self._body = body

	def json(self):
		return self._body


class _FakeAdapter:
	def __init__(self, nc):
		self._nc = nc

	async def request(self, method, url, headers=None, json=None):
		if method == 'GET' and url.endswith('/boards'):
			return _FakeResponse([self._nc.board])
		if method == 'GET' and url.endswith('/boards/5/stacks'):
			return _FakeResponse([{'id': 1, 'title': 'To do', 'cards': [{'id': 10, 'title': 'Card'}]}])
		raise AssertionError(f'unexpected request {method} {url}')


class _FakeAsyncNc:
	"""Serves one board with the given access control list, and its one card."""

	def __init__(self, board):
		global _user_counter
		_user_counter += 1
		# a user per instance, so the per-user caches of get_tools and the card map do not leak between tests
		self._user_id = f'deck-radius-test-{_user_counter}'
		self.board = board
		self.app_cfg = SimpleNamespace(endpoint='http://nc.test')
		self._session = SimpleNamespace(adapter=_FakeAdapter(self))

	@property
	def user(self):
		async def _u():
			return self._user_id

		return _u()

	async def ocs(self, method, path, json=None):
		raise AssertionError(f'unexpected OCS call {method} {path}')


def _radius(tool_name, *participant_types, **args):
	"""Run the tool's impulse hook directly, so a failing lookup fails the test instead of reading as EXTERNAL."""
	nc = _FakeAsyncNc(_board(*participant_types))
	tools = {t.name: t for t in asyncio.run(deck.get_tools(nc))}
	return asyncio.run(get_impulse_hook(tools[tool_name])(**args))


def test_a_board_shared_with_nobody_stays_with_the_user():
	assert _radius('add_card', board_id=5) == ImpulseRadius.SELF


def test_users_groups_and_teams_keep_their_reach():
	assert _radius('add_card', USER, board_id=5) == ImpulseRadius.INDIVIDUALS
	assert _radius('add_card', GROUP, board_id=5) == ImpulseRadius.GROUP
	assert _radius('add_card', TEAM, board_id=5) == ImpulseRadius.GROUP
	assert _radius('add_card', USER, GROUP, board_id=5) == ImpulseRadius.GROUP


def test_a_federated_participant_takes_the_board_outside_the_instance():
	assert _radius('add_card', USER, FEDERATED_USER, board_id=5) == ImpulseRadius.EXTERNAL


def test_an_unknown_participant_type_is_read_as_the_widest_reach():
	assert _radius('add_card', 99, board_id=5) == ImpulseRadius.EXTERNAL
	assert _radius('add_card', None, board_id=5) == ImpulseRadius.EXTERNAL


def test_assignments_and_card_writes_follow_the_board():
	assert _radius('assign_card_to_user', FEDERATED_USER, board_id=5) == ImpulseRadius.EXTERNAL
	assert _radius('add_card_comment', FEDERATED_USER, card_id=10) == ImpulseRadius.EXTERNAL
	assert _radius('add_card_comment', TEAM, card_id=10) == ImpulseRadius.GROUP


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
