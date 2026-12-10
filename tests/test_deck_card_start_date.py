# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""add_card and update_card: the start date of a card, and the dates Deck accepts.

Run standalone:

	PYTHONPATH=. python tests/test_deck_card_start_date.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import deck  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import Reversibility, classify_destructive, classify_reversibility  # noqa: E402

START = '2026-12-01T00:00:00+00:00'
DUE = '2026-12-15T00:00:00+00:00'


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
		self._nc.requests.append({'method': method, 'url': url, 'json': json})
		if method == 'GET':
			return _FakeResponse(self._nc.card)
		return _FakeResponse({'id': 10, **(json or {})})


_user_counter = 0


class _FakeAsyncNc:
	"""Serves the given card on GET and echoes the payload of a POST or PUT back."""

	def __init__(self, card=None, profile_timezone=None, deck_version='1.18.0'):
		global _user_counter
		_user_counter += 1
		# unique user per instance, so user_timezone_async's per-user cache does not leak between tests
		self._user_id = f"deck-date-test-{_user_counter}"
		self.profile_timezone = profile_timezone
		self.card = card
		self.deck_version = deck_version
		self.requests = []
		self.app_cfg = SimpleNamespace(endpoint='http://nc.test')
		self._session = SimpleNamespace(adapter=_FakeAdapter(self))

	@property
	def capabilities(self):
		async def _c():
			return {'deck': {'version': self.deck_version}}

		return _c()

	@property
	def user(self):
		async def _u():
			return self._user_id

		return _u()

	async def ocs(self, method, path, json=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': self.profile_timezone}
		raise AssertionError(f"unexpected OCS call {method} {path}")


def _card(**fields):
	return {
		'id': 10,
		'stackId': 2,
		'title': 'Card',
		'type': 'plain',
		'owner': {'uid': 'admin'},
		'description': 'text',
		'order': 0,
		'duedate': DUE,
		'startdate': START,
		'done': None,
		'deletedAt': 0,
		**fields,
	}


def _tools(nc):
	return {t.name: t for t in asyncio.run(deck.get_tools(nc))}


def _call(nc, name, **kwargs):
	asyncio.run(_tools(nc)[name].coroutine(**kwargs))
	return nc.requests[-1]['json']


def test_add_card_sends_the_start_date():
	payload = _call(_FakeAsyncNc(), 'add_card', board_id=1, stack_id=2, title='Card', start_date='2026-12-01')
	assert payload['startdate'] == '2026-12-01T00:00:00+00:00', payload


def test_add_card_reads_naive_dates_in_the_users_timezone():
	# newer Deck versions refuse a datetime without a UTC offset
	payload = _call(_FakeAsyncNc(profile_timezone='Europe/Berlin'), 'add_card', board_id=1, stack_id=2, title='Card', start_date='2026-12-01', due_date='2026-07-01T14:00')
	assert payload['startdate'] == '2026-12-01T00:00:00+01:00', payload
	assert payload['duedate'] == '2026-07-01T14:00:00+02:00', payload


def test_add_card_keeps_the_offset_it_is_given():
	payload = _call(_FakeAsyncNc(profile_timezone='Europe/Berlin'), 'add_card', board_id=1, stack_id=2, title='Card', due_date='2026-12-01T14:00:00Z')
	assert payload['duedate'] == '2026-12-01T14:00:00+00:00', payload


def test_add_card_without_start_date_leaves_it_out():
	payload = _call(_FakeAsyncNc(), 'add_card', board_id=1, stack_id=2, title='Card')
	assert 'startdate' not in payload, payload


def test_add_card_explains_an_invalid_start_date():
	try:
		_call(_FakeAsyncNc(), 'add_card', board_id=1, stack_id=2, title='Card', start_date='next monday')
	except ValueError as e:
		assert "start date 'next monday'" in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_older_deck_refuses_a_start_date_before_creating_the_card():
	nc = _FakeAsyncNc(deck_version='1.17.2')
	try:
		_call(nc, 'add_card', board_id=1, stack_id=2, title='Card', start_date='2026-12-01')
	except ValueError as e:
		assert '1.17.2' in str(e) and 'Deck 1.18' in str(e), e
	else:
		raise AssertionError('expected a ValueError')
	assert nc.requests == [], nc.requests


def test_older_deck_refuses_a_start_date_on_update():
	nc = _FakeAsyncNc(_card(startdate=None), deck_version='1.17.2')
	for start_date in ('2026-12-01', ''):
		try:
			_call(nc, 'update_card', board_id=1, stack_id=2, card_id=10, start_date=start_date)
		except ValueError as e:
			assert 'Deck 1.18' in str(e), e
		else:
			raise AssertionError('expected a ValueError')
	assert nc.requests == [], nc.requests


def test_older_deck_still_updates_cards_without_a_start_date():
	payload = _call(_FakeAsyncNc(_card(startdate=None), deck_version='1.17.2'), 'update_card', board_id=1, stack_id=2, card_id=10, title='Renamed')
	assert payload['title'] == 'Renamed', payload


def test_newer_deck_versions_take_a_start_date():
	payload = _call(_FakeAsyncNc(deck_version='2.0.0-dev.0'), 'add_card', board_id=1, stack_id=2, title='Card', start_date='2026-12-01')
	assert payload['startdate'] == '2026-12-01T00:00:00+00:00', payload


def test_update_card_keeps_the_start_date_it_leaves_out():
	# Deck clears the start date of a card whenever an update leaves it out
	payload = _call(_FakeAsyncNc(_card()), 'update_card', board_id=1, stack_id=2, card_id=10, title='Renamed')
	assert payload['startdate'] == START, payload


def test_update_card_sets_the_start_date():
	payload = _call(_FakeAsyncNc(_card()), 'update_card', board_id=1, stack_id=2, card_id=10, start_date='2026-12-03T09:00:00+01:00')
	assert payload['startdate'] == '2026-12-03T09:00:00+01:00', payload
	assert payload['duedate'] == DUE, payload


def test_update_card_removes_the_start_date_on_an_empty_string():
	payload = _call(_FakeAsyncNc(_card()), 'update_card', board_id=1, stack_id=2, card_id=10, start_date='')
	assert payload['startdate'] is None, payload


def test_changing_the_start_date_is_an_irreversible_overwrite():
	tool = _tools(_FakeAsyncNc(_card()))['update_card']
	args = {'board_id': 1, 'stack_id': 2, 'card_id': 10, 'start_date': ''}
	assert asyncio.run(classify_destructive(tool, args)) is True
	assert asyncio.run(classify_reversibility(tool, args)) == Reversibility.IRREVERSIBLE


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
