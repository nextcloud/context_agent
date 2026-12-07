# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_card_comments: since, its paging and created_at.

Run standalone:

	PYTHONPATH=. python tests/test_deck_card_comments_since.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import deck  # noqa: E402

COMMENTS_PATH = '/ocs/v2.php/apps/deck/api/v1.0/cards/9/comments'
# 2026-11-24 07:30 UTC, 08:30 in Berlin (CET, +01:00)
NOV_24_0730_UTC = int(datetime(2026, 11, 24, 7, 30, tzinfo=timezone.utc).timestamp())

_user_counter = 0


class _FakeAsyncNc:
	"""Serves /cloud/user with the given profile timezone and a card's comments like Deck does."""

	def __init__(self, profile_timezone, comments):
		global _user_counter
		_user_counter += 1
		# unique user per instance, so user_timezone_async's per-user cache does not leak between tests
		self._user_id = f"deck-comments-test-{_user_counter}"
		self.profile_timezone = profile_timezone
		self.comments = comments
		self.requests = []
		self.app_cfg = SimpleNamespace(endpoint='http://nc.test')

	@property
	def user(self):
		async def _u():
			return self._user_id

		return _u()

	async def ocs(self, method, path, json=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return {'timezone': self.profile_timezone}
		assert (method, path) == ('GET', COMMENTS_PATH), (method, path)
		self.requests.append(params)
		# like Deck: newest first, at most 200
		newest_first = sorted(self.comments, key=lambda c: c['creationDateTime'], reverse=True)
		limit = min(params['limit'], 200)
		return [dict(c) for c in newest_first[params['offset']:params['offset'] + limit]]


def _comment(comment_id, timestamp):
	return {
		'id': comment_id,
		'objectId': 9,
		'message': f'comment {comment_id}',
		'actorId': 'anna',
		'actorType': 'users',
		'actorDisplayName': 'Anna',
		# Deck formats it with DateTime::ATOM in the server's timezone
		'creationDateTime': datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
		'mentions': [],
	}


def _comments(*timestamps):
	"""Comments with ids 1, 2, ... created at the given timestamps (oldest first)."""
	return [_comment(i + 1, ts) for i, ts in enumerate(timestamps)]


def _call(nc, **kwargs):
	tools = {t.name: t for t in asyncio.run(deck.get_tools(nc))}
	return json.loads(asyncio.run(tools['list_card_comments'].coroutine(card_id=9, **kwargs)))


def _iso(timestamp):
	return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def test_without_since_lists_as_before_with_created_at():
	nc = _FakeAsyncNc('Europe/Berlin', _comments(NOV_24_0730_UTC, NOV_24_0730_UTC + 60))
	comments = _call(nc, limit=5, offset=1)
	assert [c['id'] for c in comments] == [1], comments
	assert comments[0]['created_at'] == '2026-11-24T08:30:00+01:00', comments
	assert nc.requests == [{'limit': 5, 'offset': 1}], nc.requests


def test_since_is_exclusive():
	nc = _FakeAsyncNc('UTC', _comments(NOV_24_0730_UTC - 1, NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	result = _call(nc, since=_iso(NOV_24_0730_UTC))
	assert [c['id'] for c in result['comments']] == [3], result
	assert result['truncated'] is False, result


def test_created_at_round_trips_as_since():
	nc = _FakeAsyncNc('Europe/Berlin', _comments(NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	newest = _call(nc, since=_iso(NOV_24_0730_UTC - 1))['comments'][0]
	assert _call(nc, since=newest['created_at'])['comments'] == []


def test_naive_since_is_read_in_the_users_timezone():
	nc = _FakeAsyncNc('Europe/Berlin', _comments(NOV_24_0730_UTC, NOV_24_0730_UTC + 1))
	assert [c['id'] for c in _call(nc, since='2026-11-24T08:30:00')['comments']] == [2]


def test_invalid_since_is_an_error():
	nc = _FakeAsyncNc('UTC', _comments(NOV_24_0730_UTC))
	try:
		_call(nc, since='yesterday')
	except ValueError as e:
		assert "since 'yesterday' is not an ISO datetime" in str(e), e
	else:
		raise AssertionError('expected a ValueError')


def test_stops_paging_at_since():
	nc = _FakeAsyncNc('UTC', _comments(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC + 489))
	assert [c['id'] for c in result['comments']] == list(range(500, 490, -1)), result
	assert nc.requests == [{'limit': 200, 'offset': 0}], nc.requests


def test_pages_until_since_and_limit_with_offset():
	nc = _FakeAsyncNc('UTC', _comments(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC + 49), limit=30, offset=200)
	# 450 comments are newer than since; offset 200 starts at id 300
	assert [c['id'] for c in result['comments']] == list(range(300, 270, -1)), result
	assert result['truncated'] is True, result


def test_comments_of_one_second_come_in_a_stable_order():
	class _Shuffled(_FakeAsyncNc):
		async def ocs(self, method, path, json=None, params=None):
			# like PostgreSQL: Deck sorts only by time, so a second's comments come in any order
			return list(reversed(await super().ocs(method, path, json, params)))

	nc = _Shuffled('UTC', _comments(*[NOV_24_0730_UTC] * 3, NOV_24_0730_UTC + 1))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1))
	assert [c['id'] for c in result['comments']] == [4, 3, 2, 1], result


def test_order_survives_a_change_of_the_servers_utc_offset():
	# Deck uses the server's timezone, so the offset changes with daylight saving time
	comments = [_comment(1, NOV_24_0730_UTC), _comment(2, NOV_24_0730_UTC + 1800)]
	comments[0]['creationDateTime'] = '2026-11-24T09:30:00+02:00'
	comments[1]['creationDateTime'] = '2026-11-24T08:30:00+01:00'
	result = _call(_FakeAsyncNc('UTC', comments), since=_iso(NOV_24_0730_UTC - 1))
	assert [c['id'] for c in result['comments']] == [2, 1], result


def test_last_batch_is_not_truncated():
	nc = _FakeAsyncNc('UTC', _comments(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC + 49), limit=200, offset=400)
	assert [c['id'] for c in result['comments']] == list(range(100, 50, -1)), result
	assert result['truncated'] is False, result


def test_limit_is_capped_at_a_page():
	nc = _FakeAsyncNc('UTC', _comments(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 300)))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=1000)
	assert len(result['comments']) == 200 and result['truncated'] is True, len(result['comments'])


class _TiesInAnyOrder(_FakeAsyncNc):
	"""Like Deck on PostgreSQL: comments of one second come in another order on each request."""

	async def ocs(self, method, path, json=None, params=None):
		if path == '/ocs/v2.php/cloud/user':
			return await super().ocs(method, path, json, params)
		self.requests.append(params)
		flip = len(self.requests) % 2 == 0
		newest_first = sorted(
			self.comments,
			key=lambda c: (c['creationDateTime'], c['id'] if flip else -c['id']),
			reverse=True,
		)
		return [dict(c) for c in newest_first[params['offset']:params['offset'] + min(params['limit'], 200)]]


def test_page_boundary_inside_one_second_loses_no_comment():
	# seven comments per second, so pages of 200 end inside a second
	nc = _TiesInAnyOrder('UTC', _comments(*[NOV_24_0730_UTC + i // 7 for i in range(450)]))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=200, offset=0)
	ids = [c['id'] for c in result['comments']]
	seen = ids + [c['id'] for c in _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=200, offset=200)['comments']]
	seen += [c['id'] for c in _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=200, offset=400)['comments']]
	assert sorted(seen) == list(range(1, 451)), (len(seen), len(set(seen)))


def test_a_page_of_one_second_still_moves_on():
	nc = _FakeAsyncNc('UTC', _comments(*[NOV_24_0730_UTC] * 250))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=200, offset=200)
	assert len(result['comments']) == 50, len(result['comments'])
	assert [r['offset'] for r in nc.requests] == [0, 200], nc.requests


def test_too_many_comments_after_since_is_an_error():
	pages, deck.MAX_COMMENT_PAGES = deck.MAX_COMMENT_PAGES, 2
	try:
		nc = _FakeAsyncNc('UTC', _comments(*range(NOV_24_0730_UTC, NOV_24_0730_UTC + 500)))
		_call(nc, since=_iso(NOV_24_0730_UTC - 1))
	except ValueError as e:
		assert 'too many comments newer than since' in str(e), e
	else:
		raise AssertionError('expected a ValueError')
	finally:
		deck.MAX_COMMENT_PAGES = pages


def test_negative_offset_starts_at_the_newest():
	nc = _FakeAsyncNc('UTC', _comments(NOV_24_0730_UTC, NOV_24_0730_UTC + 1, NOV_24_0730_UTC + 2))
	result = _call(nc, since=_iso(NOV_24_0730_UTC - 1), limit=2, offset=-5)
	assert [c['id'] for c in result['comments']] == [3, 2] and result['truncated'] is True, result


def test_card_without_comments():
	nc = _FakeAsyncNc('UTC', [])
	assert _call(nc, since=_iso(NOV_24_0730_UTC)) == {'comments': [], 'truncated': False}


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
