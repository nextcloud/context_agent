# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""get_out_of_office: what is said about an absence, and about not finding one.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_get_out_of_office.py

or via pytest when available. The server is a fake answering in the shape Nextcloud does.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from urllib.parse import unquote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api import NextcloudException  # noqa: E402

from ex_app.lib.all_tools.lib.out_of_office import out_of_office  # noqa: E402

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
API = '/ocs/v2.php/apps/dav/api/v1/outOfOffice/'


def _absence(first, last, replacement=''):
	return {
		'id': 1, 'userId': 'x', 'firstDay': first, 'lastDay': last, 'status': 'On vacation', 'message': 'Back soon',
		'replacementUserId': replacement, 'replacementUserDisplayName': replacement.title(),
	}


class _FakeNc:
	"""absences: user id -> absence; in_effect: the ids /now answers for; users: who autocomplete finds, never the current user"""

	def __init__(self, absences=None, in_effect=(), users=('alice', 'bob'), error=None, dav=None):
		self.absences = absences or {}
		self.in_effect = in_effect
		self.users = users
		self.error = error
		self.dav = {'absence-supported': True} if dav is None else dav
		self.paths = []

	@property
	async def user(self):
		return 'me'

	@property
	async def capabilities(self):
		return {'dav': self.dav}

	async def ocs(self, method, path, params=None):
		assert method == 'GET'
		self.paths.append(path)
		if path == '/ocs/v2.php/core/autocomplete/get':
			return [{'id': u, 'label': u.title()} for u in self.users if u != 'me' and params['search'].casefold() in u.casefold()]
		if self.error:
			raise NextcloudException(self.error)
		assert path.startswith(API), path
		user, _, now = path[len(API):].partition('/')
		user = unquote(user)
		if user not in self.absences or (now and user not in self.in_effect):
			raise NextcloudException(404)
		return self.absences[user]


def _ask(nc, user_id=None, now=NOW):
	return asyncio.run(out_of_office(nc, user_id, now))


def test_current_absence_with_replacement():
	nc = _FakeNc({'alice': _absence('2026-12-28', '2027-01-08', 'bob')}, in_effect=('alice',))
	assert _ask(nc, 'alice') == {
		'user_id': 'alice', 'state': 'absent_now', 'first_day': 'Monday, 2026-12-28', 'last_day': 'Friday, 2027-01-08',
		'status': 'On vacation', 'message': 'Back soon', 'replacement': {'user_id': 'bob', 'name': 'Bob'},
	}


def test_absence_that_is_not_in_effect_is_past_or_upcoming():
	for first, last, state in (
		('2027-01-18', '2027-01-22', 'upcoming'), ('2026-12-01', '2026-12-30', 'past'),
	):
		result = _ask(_FakeNc({'bob': _absence(first, last)}), 'bob')
		assert result['state'] == state, result
		assert 'replacement' not in result


def test_one_day_absence_around_midnight_in_another_timezone():
	nc = _FakeNc({'bob': _absence('2026-12-31', '2026-12-31')})
	# Not begun yet in Los Angeles, already over in Tokyo
	assert _ask(nc, 'bob', datetime(2026, 12, 31, 7, 0, tzinfo=timezone.utc))['state'] == 'upcoming'
	assert _ask(nc, 'bob', datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc))['state'] == 'past'


def test_no_absence_is_only_reported_for_a_user_that_exists():
	assert _ask(_FakeNc(), 'alice') == {'user_id': 'alice', 'state': 'none'}
	for users in (('alice',), ('marcel.m',), ()):
		result = _ask(_FakeNc(users=users), 'marcel')
		assert result['state'] == 'unknown' and 'find_person_in_users' in result['note'], result


def test_user_id_in_another_case_is_found():
	nc = _FakeNc({'alice': _absence('2026-12-28', '2027-01-08')}, in_effect=('alice',))
	result = _ask(nc, 'Alice')
	assert (result['user_id'], result['state']) == ('alice', 'absent_now')


def test_current_user_by_default():
	for user_id in (None, '', ' '):
		nc = _FakeNc()
		assert _ask(nc, user_id) == {'user_id': 'me', 'state': 'none'}
		assert nc.paths == [f'{API}me']


def test_user_id_cannot_change_the_path():
	nc = _FakeNc({'a/b@example.net': _absence('2027-01-18', '2027-01-22')})
	assert _ask(nc, 'a/b@example.net')['state'] == 'upcoming'
	assert nc.paths[0] == f'{API}a%2Fb%40example.net'


def test_other_errors_are_not_taken_for_no_absence():
	try:
		_ask(_FakeNc(error=503), 'alice')
	except NextcloudException as e:
		assert e.status_code == 503
	else:
		raise AssertionError('expected an error')


def test_absences_turned_off_are_not_taken_for_no_absence():
	nc = _FakeNc(dav={})
	result = _ask(nc, 'alice')
	assert result['state'] == 'unknown' and 'turned off' in result['note'], result
	assert nc.paths == []


def test_one_day_absence_in_new_zealand_is_past_once_it_has_ended():
	# The day ends at 11:00 UTC there
	nc = _FakeNc({'bob': _absence('2026-12-31', '2026-12-31')})
	assert _ask(nc, 'bob', datetime(2026, 12, 31, 11, 30, tzinfo=timezone.utc))['state'] == 'past'


def test_own_user_id_in_another_case_is_found():
	nc = _FakeNc({'me': _absence('2026-12-28', '2027-01-08')}, in_effect=('me',), users=('me', 'alice'))
	result = _ask(nc, 'Me')
	assert (result['user_id'], result['state']) == ('me', 'absent_now'), result


def test_absence_of_a_deleted_account_is_not_reported_as_real():
	# The server keeps the absence, but /now does not answer for a user that is gone
	result = _ask(_FakeNc({'carol': _absence('2026-12-28', '2027-01-29')}), 'carol')
	assert result['state'] == 'unknown' and 'first_day' not in result, result
	# Without a contradiction the user may exist and only be hidden from the current one
	result = _ask(_FakeNc({'carol': _absence('2027-01-18', '2027-01-29')}), 'carol')
	assert result['state'] == 'upcoming' and 'deleted account' in result['note'], result
	assert 'note' not in _ask(_FakeNc({'bob': _absence('2027-01-18', '2027-01-29')}), 'bob')


def test_dates_in_another_format_are_passed_on():
	absences = {'bob': _absence('28.12.2026', '08.01.2027')}
	result = _ask(_FakeNc(absences, in_effect=('bob',)), 'bob')
	assert (result['state'], result['first_day'], result['last_day']) == ('absent_now', '28.12.2026', '08.01.2027')
	result = _ask(_FakeNc(absences), 'bob')
	assert result['state'] == 'unknown' and 'not absent now' in result['note'], result


if __name__ == '__main__':
	for test_name, test in list(globals().items()):
		if test_name.startswith('test_'):
			test()
			print('ok', test_name)
	print('PASS')
