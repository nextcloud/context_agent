# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's out-of-office period, as set in their Nextcloud settings."""
from datetime import date, datetime, time, timezone
from urllib.parse import quote

from nc_py_api import AsyncNextcloudApp, NextcloudException

from ex_app.lib.all_tools.lib.tz import weekday_date


def _parse_day(value: str) -> date | None:
	try:
		return date.fromisoformat(value)
	except ValueError:
		return None


async def _get(nc: AsyncNextcloudApp, user_id: str, suffix: str = '') -> dict | None:
	try:
		return await nc.ocs('GET', f"/ocs/v2.php/apps/dav/api/v1/outOfOffice/{quote(user_id, safe='')}{suffix}")
	except NextcloudException as e:
		if e.status_code != 404:
			raise
		return None


async def _account_id(nc: AsyncNextcloudApp, user_id: str) -> str | None:
	"""The id of the account in its exact spelling, or None if the current user cannot look it up."""
	try:
		found = await nc.ocs('GET', '/ocs/v2.php/core/autocomplete/get', params={
			'search': user_id, 'shareTypes[]': 0, 'limit': 25,
		})
	except NextcloudException:
		return None
	ids = [str(entry.get('id')) for entry in found or []]
	if user_id in ids:
		return user_id
	return next((i for i in ids if i.casefold() == user_id.casefold()), None)


def _not_now(first: date, now: datetime) -> str:
	"""Whether a period the server says is not in effect is over or yet to come.

	It starts at midnight in the absent user's timezone, which is not known here. By 11:00 UTC the first day
	has begun everywhere from UTC-11 on, so a period that is not in effect after that is over. Before that it
	has not begun, except for a single day in UTC+14, which ends at 10:00 UTC and is called upcoming for an
	hour too long.
	"""
	return 'upcoming' if now < datetime.combine(first, time(11), timezone.utc) else 'past'


def _covers_everywhere(first: date, last: date, now: datetime) -> bool:
	"""Whether now is within the period in every timezone, from UTC-12 to UTC+14."""
	return datetime.combine(first, time(12), timezone.utc) <= now < datetime.combine(last, time(10), timezone.utc)


async def out_of_office(nc: AsyncNextcloudApp, user_id: str | None, now: datetime) -> dict:
	own_id = await nc.user
	user_id = (user_id or '').strip() or own_id
	if user_id.casefold() == own_id.casefold():
		# The lookup below never finds the current user
		user_id = own_id
	if not (await nc.capabilities).get('dav', {}).get('absence-supported'):
		return {
			'user_id': user_id,
			'state': 'unknown',
			'note': 'Absences are turned off on this Nextcloud, so whether the user is absent cannot be looked up.',
		}
	absence = await _get(nc, user_id)
	if absence is None and user_id != own_id:
		# The server gives the same answer for a user without an absence, one that does not exist, and one
		# whose id is spelled in another case
		account_id = await _account_id(nc, user_id)
		if account_id is None:
			return {
				'user_id': user_id,
				'state': 'unknown',
				'note': (
					'No absence was found, but neither was a user with this id, so do not conclude that the person is'
					' available. Look up the user id with find_person_in_users.'
				),
			}
		if account_id != user_id:
			user_id = account_id
			absence = await _get(nc, user_id)
	if absence is None:
		return {'user_id': user_id, 'state': 'none'}

	# The server stores the dates as they were sent to it, in any form PHP can read
	first, last = _parse_day(absence['firstDay']), _parse_day(absence['lastDay'])
	# The server judges this in the absent user's timezone
	in_effect = await _get(nc, user_id, '/now') is not None
	if not in_effect and first and last and _covers_everywhere(first, last, now):
		# The server keeps the absence of a deleted account, but says it is not in effect
		return {
			'user_id': user_id,
			'state': 'unknown',
			'note': 'An absence was found, but the user does not seem to exist any more. Do not report it.',
		}
	if in_effect:
		state = 'absent_now'
	else:
		state = _not_now(first, now) if first else 'unknown'
	result = {
		'user_id': user_id,
		'state': state,
		'first_day': weekday_date(first) if first else absence['firstDay'],
		'last_day': weekday_date(last) if last else absence['lastDay'],
		'status': absence.get('status') or None,
		'message': absence.get('message') or None,
	}
	if absence.get('replacementUserId'):
		result['replacement'] = {
			'user_id': absence['replacementUserId'],
			'name': absence.get('replacementUserDisplayName') or absence['replacementUserId'],
		}
	if state == 'unknown':
		result['note'] = 'The user is not absent now. The dates are in an unusual format; they may be past or upcoming.'
	elif not in_effect and user_id != own_id and await _account_id(nc, user_id) is None:
		# Not conclusive: an admin can restrict which users can be looked up
		result['note'] = 'The user could not be looked up, so this may be the absence of a deleted account.'
	return result
