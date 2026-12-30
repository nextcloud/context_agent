# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""list_pending_invitations: which events count as an invitation the user has not answered.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_list_pending_invitations.py

or via pytest when available. The CalDAV server is a fake answering in the shape Nextcloud does.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar  # noqa: E402

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
DAV = '/remote.php/dav'
ME = f'{DAV}/principals/users/me/'
ALICE = f'{DAV}/principals/users/alice/'
ORGANIZER = 'ORGANIZER;CN=Alice:mailto:alice@example.net'


def _attendee(partstat='NEEDS-ACTION', address='mailto:me@example.net', extra=''):
	return 'ATTENDEE;CN=Me' + (f';PARTSTAT={partstat}' if partstat else '') + extra + ':' + address


def _vevent(uid, *lines, start='20270104T090000Z', organizer=ORGANIZER):
	return '\r\n'.join([
		'BEGIN:VEVENT', f'UID:{uid}', 'DTSTAMP:20261201T000000Z', f'DTSTART:{start}', 'DURATION:PT1H',
		f'SUMMARY:{uid}', *([organizer] if organizer else []), *lines, 'END:VEVENT',
	])


def _ics(*vevents):
	return '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//test//EN', *vevents, 'END:VCALENDAR', ''])


def _multistatus(*responses):
	return (
		'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
		+ ''.join(
			f'<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>'
			'<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
			for href, prop in responses
		) + '</d:multistatus>'
	)


class _FakeDav:
	"""calendars: name -> (owner principal, [ics]) or an HTTP status its REPORT fails with"""

	def __init__(self, calendars, emails=('me@example.net',)):
		self.calendars = calendars
		self.emails = emails
		self.home_headers = None
		self.queries = []

	async def request(self, method, url, headers=None, data=None):
		if method == 'REPORT':
			self.queries.append(data)
			_, events = self.calendars[url.strip('/').rsplit('/', 1)[-1]]
			if isinstance(events, int):
				return SimpleNamespace(status_code=events, text='')
			body = _multistatus(*(
				(f'{url}{i}.ics', f'<c:calendar-data>{escape(event)}</c:calendar-data>') for i, event in enumerate(events)
			))
		elif url == '/':
			body = _multistatus((f'{DAV}/', f'<d:current-user-principal><d:href>{ME}</d:href></d:current-user-principal>'))
		elif url == '/principals/users/me/':
			addresses = ''.join(f'<d:href>{a}</d:href>' for a in [*(f'mailto:{e}' for e in self.emails), ME])
			body = _multistatus((ME, (
				f'<c:calendar-home-set><d:href>{DAV}/calendars/me/</d:href></c:calendar-home-set>'
				f'<c:calendar-user-address-set>{addresses}</c:calendar-user-address-set>'
			)))
		else:
			assert url == '/calendars/me/', url
			self.home_headers = headers
			body = _multistatus(*(
				(f'{DAV}/calendars/me/{name}/', (
					f'<d:displayname>{name}</d:displayname><d:owner><d:href>{owner}</d:href></d:owner>'
					'<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>'
				)) for name, (owner, _) in self.calendars.items()
			))
		return SimpleNamespace(status_code=207, text=body)


class _FakeNc:
	def __init__(self, dav, timezone_name):
		cfg = SimpleNamespace(endpoint='http://nc', dav_endpoint=f'http://nc{DAV}')
		self._session = SimpleNamespace(adapter_dav=dav, cfg=cfg)
		self.timezone_name = timezone_name

	@property
	async def user(self):
		return 'me'

	async def ocs(self, method, path):
		assert (method, path) == ('GET', '/ocs/v2.php/cloud/user')
		return {'id': 'me', 'timezone': self.timezone_name}


def _list(*events, **kwargs):
	return _run(_FakeDav({'personal': (ME, list(events))}, **kwargs))


def _run(dav, now=NOW, timezone_name=None):
	return asyncio.run(calendar._pending_invitations(_FakeNc(dav, timezone_name), now))


def _uids(result):
	return [invitation['uid'] for invitation in result['invitations']]


def test_an_unanswered_invitation_is_listed_with_its_organizer():
	result = _list(_ics(_vevent('planning', _attendee(), 'LOCATION:Room 1')))
	assert result == {
		'checked_from': '2026-12-29T12:00:00+00:00',
		'checked_until': '2028-01-03T12:00:00+00:00',
		'total': 1,
		'invitations': [{
			'uid': 'planning', 'calendar': 'personal', 'summary': 'planning',
			'start': '2027-01-04T09:00:00+00:00', 'end': '2027-01-04T10:00:00+00:00', 'all_day': False,
			'timezone': 'UTC', 'location': 'Room 1',
			'organizer': {'name': 'Alice', 'email': 'alice@example.net'},
		}],
	}


def test_answered_invitations_are_left_out():
	assert _uids(_list(*(_ics(_vevent(p, _attendee(p))) for p in ('ACCEPTED', 'DECLINED', 'TENTATIVE', 'DELEGATED')))) == []


def test_somebody_else_not_having_answered_does_not_count():
	bob = _attendee(address='mailto:bob@example.net')
	assert _uids(_list(_ics(_vevent('a', _attendee('ACCEPTED'), bob)), _ics(_vevent('b', bob)), _ics(_vevent('c')))) == []


def test_an_attendee_without_partstat_has_not_answered():
	assert _uids(_list(_ics(_vevent('a', _attendee(None))))) == ['a']


def test_the_user_is_recognized_by_any_address_in_any_case():
	events = [
		_ics(_vevent('case', _attendee(address='MAILTO:Me@Example.net'))),
		_ics(_vevent('second', _attendee(address='mailto:me@work.example'))),
		_ics(_vevent('principal', _attendee(address=ME.rstrip('/')))),
		_ics(_vevent('email-param', _attendee(address='urn:uuid:1', extra=';EMAIL=me@example.net'))),
	]
	assert sorted(_uids(_list(*events, emails=('me@example.net', 'me@work.example')))) == [
		'case', 'email-param', 'principal', 'second',
	]


def test_an_answer_under_one_of_two_addresses_is_an_answer():
	event = _ics(_vevent('a', _attendee('ACCEPTED'), _attendee(address='mailto:me@work.example')))
	assert _uids(_list(event, emails=('me@example.net', 'me@work.example'))) == []


def test_own_cancelled_and_past_events_are_left_out():
	assert _uids(_list(
		_ics(_vevent('own', _attendee(), organizer='ORGANIZER:mailto:ME@example.net')),
		_ics(_vevent('cancelled', _attendee(), 'STATUS:CANCELLED')),
		_ics(_vevent('past', _attendee(), start='20261228T090000Z')),
	)) == []


def test_invitations_come_soonest_first():
	assert _uids(_list(
		_ics(_vevent('later', _attendee(), start='20270301T090000Z')),
		_ics(_vevent('sooner', _attendee(), start='20270105T090000Z')),
	)) == ['sooner', 'later']


def test_an_unanswered_series_is_one_invitation_at_its_next_occurrence():
	result = _list(_ics(_vevent('weekly', _attendee(), 'RRULE:FREQ=WEEKLY', start='20261207T090000Z')))
	[invitation] = result['invitations']
	assert invitation['start'] == '2027-01-04T09:00:00+00:00'
	assert invitation['invited_to'] == 'the whole series'
	assert invitation['recurrence'] == {'recurring': True, 'frequency': 'weekly'}


def test_a_moved_occurrence_of_an_accepted_series_is_its_own_invitation():
	result = _list(_ics(
		_vevent('weekly', _attendee('ACCEPTED'), 'RRULE:FREQ=WEEKLY;COUNT=5'),
		_vevent('weekly', _attendee(), 'RECURRENCE-ID:20270111T090000Z', start='20270111T140000Z'),
	))
	assert [(i['start'], i['invited_to']) for i in result['invitations']] == [
		('2027-01-11T14:00:00+00:00', 'only this occurrence'),
	]


def test_a_change_to_all_following_occurrences_is_one_invitation():
	result = _list(_ics(
		_vevent('weekly', _attendee('ACCEPTED'), 'RRULE:FREQ=WEEKLY;COUNT=6'),
		_vevent('weekly', _attendee(), 'RECURRENCE-ID;RANGE=THISANDFUTURE:20270111T090000Z', start='20270111T140000Z'),
		_vevent('weekly', _attendee(), 'RECURRENCE-ID:20270125T090000Z', start='20270126T080000Z'),
	))
	assert result['total'] == 2
	assert [(i['start'], i['invited_to']) for i in result['invitations']] == [
		('2027-01-11T14:00:00+00:00', 'this and all following occurrences'),
		('2027-01-26T08:00:00+00:00', 'only this occurrence'),
	]


def test_an_invitation_to_a_single_occurrence_without_the_series_is_listed():
	result = _list(_ics(_vevent('weekly', _attendee(), 'RECURRENCE-ID:20270111T090000Z', start='20270111T090000Z')))
	assert [(i['start'], i['invited_to']) for i in result['invitations']] == [
		('2027-01-11T09:00:00+00:00', 'only this occurrence'),
	]


def test_calendars_shared_by_others_and_subscriptions_are_not_read():
	dav = _FakeDav({
		'personal': (ME, [_ics(_vevent('mine', _attendee()))]),
		'shared': (ALICE, [_ics(_vevent('organizers-copy', _attendee()))]),
	})
	assert _uids(_run(dav)) == ['mine']
	assert not any('webcal' in header.lower() for header in dav.home_headers)


def test_a_broken_event_or_calendar_is_reported_and_hides_nothing_else():
	result = _run(_FakeDav({
		'personal': (ME, ['BEGIN:VCALENDAR\r\nnonsense', _ics(_vevent('a', _attendee()))]),
		'work': (ME, 503),
	}))
	assert _uids(result) == ['a']
	assert [failure['calendar'] for failure in result['failures']] == ['personal', 'work']
	assert 'may be more' in result['warning']


def test_a_user_without_an_email_address_is_told_so():
	assert 'no email address' in _list(emails=())['note']
	assert 'note' not in _list()


def test_all_day_and_floating_events_follow_the_users_timezone():
	all_day = _ics(_vevent('all-day', _attendee()).replace('DTSTART:20270104T090000Z', 'DTSTART;VALUE=DATE:20261229').replace(
		'DURATION:PT1H', 'DTEND;VALUE=DATE:20261230'))
	floating = _ics(_vevent('floating', _attendee(), start='20261229T180000'))

	def listed(now, timezone_name):
		dav = _FakeDav({'personal': (ME, [all_day, floating])})
		return _uids(_run(dav, now, timezone_name)), dav.queries

	# 17:00 on the 29th in Los Angeles, already the 30th in UTC
	uids, [query] = listed(datetime(2026, 12, 30, 1, 0, tzinfo=timezone.utc), 'America/Los_Angeles')
	assert uids == ['all-day', 'floating']
	# The server reads both events as UTC, so it has to be asked for more than what is still going on
	assert 'start="20261229T010000Z"' in query
	# 01:00 on the 30th in Kyiv, still the 29th in UTC
	assert listed(datetime(2026, 12, 29, 23, 0, tzinfo=timezone.utc), 'Europe/Kyiv')[0] == []


def test_the_order_of_all_day_events_holds_across_a_clock_change():
	all_day = _vevent('all-day', _attendee(), start='20270701').replace('DTSTART:', 'DTSTART;VALUE=DATE:').replace(
		'DURATION:PT1H', 'DURATION:P1D')
	# 00:30 in Berlin in summer, after the start of the day
	timed = _vevent('timed', _attendee(), start='20270630T223000Z')
	dav = _FakeDav({'personal': (ME, [_ics(timed), _ics(all_day)])})
	assert _uids(_run(dav, timezone_name='Europe/Berlin')) == ['all-day', 'timed']


if __name__ == '__main__':
	for name, test in list(globals().items()):
		if name.startswith('test_'):
			test()
			print('ok', name)
	print('PASS')
