# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""delete_event: what it removes, what it refuses, and how its calls are classified.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_delete_event.py

or via pytest when available. The CalDAV server is a fake answering in the shape Nextcloud does.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from icalendar import Calendar  # noqa: E402

from ex_app.lib.all_tools import calendar  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	ImpulseRadius,
	Reversibility,
	classify_destructive,
	classify_item_count,
	classify_reversibility,
	classify_tool_call,
	describe_tool_call,
)

# A Nextcloud installed in a subfolder, where the hrefs the server returns include it
DAV = '/cloud/remote.php/dav'
MINE = f'{DAV}/principals/users/me/'
ALICES = f'{DAV}/principals/users/alice/'
BY_ME = ('ORGANIZER:mailto:me@example.net', 'ATTENDEE;PARTSTAT=ACCEPTED:mailto:me@example.net',
	'ATTENDEE:mailto:alice@example.net', 'ATTENDEE:mailto:guest@elsewhere.example')
BY_ALICE = ('ORGANIZER:mailto:alice@example.net', 'ATTENDEE;PARTSTAT=ACCEPTED:mailto:Me@example.net',
	'ATTENDEE:mailto:bob@example.net')
WEEKLY = 'RRULE:FREQ=WEEKLY;COUNT=4'
ARGS = {'calendar_name': 'Work', 'event_uid': 'e1', 'last_modified': '2027-01-04T08:15:30+00:00'}


def _vevent(*lines, uid='e1', start='20270111T090000', summary='Sync'):
	return '\r\n'.join([
		'BEGIN:VEVENT', f'UID:{uid}', 'DTSTAMP:20261201T000000Z', f'DTSTART;TZID=Europe/Berlin:{start}', 'DURATION:PT1H',
		f'SUMMARY:{summary}', *lines, 'END:VEVENT',
	])


def _ics(*vevents):
	return '\r\n'.join(['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//test//EN', *vevents, 'END:VCALENDAR', ''])


class _FakeNc:
	"""calendars: (display name, uri, owner principal, {file: ics})"""

	def __init__(self, *calendars, write_status=204, trash_seconds=2592000):
		self.calendars = calendars
		self.trash_seconds = trash_seconds
		self.write_status = write_status
		self.writes = []
		self.last_modified = 'Mon, 04 Jan 2027 08:15:30 GMT'
		self.app_cfg = SimpleNamespace(endpoint='http://nc/cloud')
		cfg = SimpleNamespace(endpoint='http://nc/cloud', dav_endpoint=f'http://nc{DAV}')
		self._session = SimpleNamespace(adapter_dav=self, cfg=cfg)

	@property
	async def user(self):
		return 'me'

	async def request(self, method, url, headers=None, data=None):
		path = url.removeprefix(f'http://nc{DAV}')
		if method in ('PUT', 'DELETE'):
			self.writes.append((method, path, headers['If-Match'], data))
			return SimpleNamespace(status_code=self.write_status, text='')
		if path == '/principals/users/me/':
			responses = [(MINE, (
				f'<c:calendar-user-address-set><d:href>mailto:me@example.net</d:href><d:href>{MINE}</d:href>'
				'</c:calendar-user-address-set>'
			))]
		elif path == '/calendars/me/trashbin/':
			responses = [(f'{DAV}{path}', (
				'<x1:trash-bin-retention-duration xmlns:x1="http://nextcloud.com/ns">'
				f'{self.trash_seconds}</x1:trash-bin-retention-duration>'
			))]
		elif method == 'PROPFIND':
			assert path == '/calendars/me/', url
			responses = [
				(f'{DAV}/calendars/me/{uri}/', (
					f'<d:displayname>{name}</d:displayname><d:owner><d:href>{owner}</d:href></d:owner>'
				)) for name, uri, owner, _ in self.calendars
			]
		else:
			[events] = [events for _, uri, _, events in self.calendars if path == f'/calendars/me/{uri}/']
			responses = [
				(f'{DAV}{path}{file}', (
					f'<d:getetag>"{file}-1"</d:getetag><d:getlastmodified>{self.last_modified}</d:getlastmodified>'
					f'<c:calendar-data>{escape(ics)}</c:calendar-data>'
				))
				for file, ics in events.items()
			]
		return SimpleNamespace(status_code=207, text=(
			'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
			+ ''.join(
				f'<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>'
				'<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>' for href, prop in responses
			) + '</d:multistatus>'
		))


def _with(*vevents, owner=MINE, **kwargs):
	return _FakeNc(('Work', 'work', owner, {'e.ics': _ics(*vevents)}), **kwargs)


async def _tool(nc):
	async def no_sync_client(_nc):
		return None
	with patch.object(calendar, 'sync_client', no_sync_client):
		return next(tool for tool in await calendar.get_tools(nc) if tool.name == 'delete_event')


def _call(nc, **args):
	async def run():
		return await (await _tool(nc)).ainvoke({**ARGS, **args})
	return asyncio.run(run())


def _error(nc, **args):
	try:
		result = _call(nc, **args)
	except Exception as e:
		return str(e)
	raise AssertionError(f'expected an error, got {result!r}')


def _classify(nc, **args):
	async def run():
		tool = await _tool(nc)
		args_ = {**ARGS, **args}
		return (
			await classify_tool_call(tool, args_), await classify_reversibility(tool, args_),
			await classify_item_count(tool, args_, 50), await classify_destructive(tool, args_),
		)
	return asyncio.run(run())


def _label(nc, **args):
	async def run():
		return await describe_tool_call(await _tool(nc), {**ARGS, **args})
	return asyncio.run(run())


def test_a_private_event_is_deleted_in_the_version_that_was_read():
	nc = _with(_vevent())
	assert _call(nc) == 'Deleted the event "Sync" on Monday, 2027-01-11. The calendar trash bin keeps it for a while.'
	assert nc.writes == [('DELETE', '/calendars/me/work/e.ics', '"e.ics-1"', None)]


def test_a_recurring_event_is_not_deleted_without_saying_which_part():
	nc = _with(_vevent(WEEKLY))
	assert 'Nothing was deleted' in _error(nc)
	assert 'not both' in _error(nc, occurrence_start='2027-01-11T09:00:00+01:00', whole_series=True)
	assert nc.writes == []


def test_the_whole_series_is_deleted_when_asked_for():
	nc = _with(_vevent(WEEKLY))
	assert 'the whole series "Sync"' in _call(nc, whole_series=True)
	assert [method for method, *_ in nc.writes] == ['DELETE']


def _dates_left(nc):
	import recurring_ical_events
	[(method, path, etag, data)] = nc.writes
	assert (method, path, etag) == ('PUT', '/calendars/me/work/e.ics', '"e.ics-1"')
	return [f"{o['DTSTART'].dt:%m-%d %H:%M}" for o in recurring_ical_events.of(Calendar.from_ical(data)).all()]


def test_one_occurrence_is_taken_out_and_the_others_stay():
	# as search_calendar_events returns it, in UTC, in the event's own local time, and as a date
	for start in ('2027-01-18T09:00:00+01:00', '2027-01-18T08:00:00Z', '2027-01-18T09:00:00', '2027-01-18'):
		nc = _with(_vevent(WEEKLY))
		assert 'on Monday, 2027-01-18; the rest of the series stays' in _call(nc, occurrence_start=start)
		assert _dates_left(nc) == ['01-11 09:00', '01-25 09:00', '02-01 09:00'], start
		assert 'EXDATE;TZID=Europe/Berlin:20270118T090000' in nc.writes[0][3]


def test_a_moved_occurrence_is_found_at_its_new_time_and_does_not_reappear_at_the_old_one():
	moved = _vevent('RECURRENCE-ID;TZID=Europe/Berlin:20270118T090000', start='20270119T140000')
	nc = _with(_vevent(WEEKLY), moved)
	_call(nc, occurrence_start='2027-01-19T14:00:00+01:00')
	assert _dates_left(nc) == ['01-11 09:00', '01-25 09:00', '02-01 09:00']
	# not even as an entry of its own, which other clients would still show
	assert 'RECURRENCE-ID' not in nc.writes[0][3]
	assert 'has no occurrence' in _error(_with(_vevent(WEEKLY), moved), occurrence_start='2027-01-18T09:00:00+01:00')


def test_an_all_day_occurrence_is_taken_out_as_a_date():
	event = _vevent(WEEKLY, start='20270111').replace('DTSTART;TZID=Europe/Berlin', 'DTSTART;VALUE=DATE').replace('PT1H', 'P1D')
	nc = _with(event)
	_call(nc, occurrence_start='2027-01-18')
	assert 'EXDATE;VALUE=DATE:20270118' in nc.writes[0][3]


def test_an_outlook_timezone_name_is_kept():
	nc = _with(_vevent(WEEKLY, 'EXDATE;TZID=W. Europe Standard Time:20270125T090000').replace('Europe/Berlin', 'W. Europe Standard Time'))
	_call(nc, occurrence_start='2027-01-18T09:00:00+01:00')
	assert _dates_left(nc) == ['01-11 09:00', '02-01 09:00']
	assert 'EXDATE;TZID=W. Europe Standard Time:20270118T090000' in nc.writes[0][3]
	assert 'Europe/Berlin' not in nc.writes[0][3]


def test_deleting_the_last_occurrence_left_deletes_the_event():
	nc = _with(_vevent('RRULE:FREQ=WEEKLY;COUNT=2', 'EXDATE;TZID=Europe/Berlin:20270111T090000'))
	_call(nc, occurrence_start='2027-01-18T09:00:00+01:00')
	assert [method for method, *_ in nc.writes] == ['DELETE']


def test_a_wrong_start_deletes_nothing():
	for vevent in (_vevent(WEEKLY), _vevent()):
		nc = _with(vevent)
		assert 'has no occurrence' in _error(nc, occurrence_start='2027-01-12T09:00:00+01:00')
		assert 'Invalid occurrence_start' in _error(nc, occurrence_start='next Monday')
		assert nc.writes == []


def test_unknown_calendars_and_events_are_named():
	assert "No calendar named 'Home'" in _error(_with(_vevent()), calendar_name='Home')
	# the server's text match finds this one too
	nc = _with(_vevent(uid='e1-other'))
	assert "No event with the uid 'e1'" in _error(nc)
	assert nc.writes == []


def test_an_event_changed_meanwhile_or_in_a_read_only_calendar_is_reported():
	assert 'changed in the meantime' in _error(_with(_vevent(), write_status=412))
	assert 'not allowed' in _error(_with(_vevent(), write_status=403))
	# what Nextcloud answers in a calendar shared read-only
	assert 'not allowed' in _error(_with(_vevent(), owner=ALICES, write_status=404))
	assert 'not allowed' in _error(_with(_vevent(WEEKLY), owner=ALICES, write_status=404), occurrence_start='2027-01-18')


def test_an_event_changed_since_it_was_looked_up_is_neither_shown_nor_deleted():
	nc = _with(_vevent())
	assert _classify(nc)[0] == ImpulseRadius.SELF
	# While the confirmation waits, the event becomes another one with other people
	nc.calendars = _with(_vevent(*BY_ME, summary='Board meeting')).calendars
	nc.last_modified = 'Mon, 04 Jan 2027 08:15:31 GMT'
	assert 'it was changed since' in _error(nc)
	assert nc.writes == []
	# Confirmed as the worst case, without naming an event nobody looked up
	assert _classify(nc) == (ImpulseRadius.EXTERNAL, Reversibility.IRREVERSIBLE, None, True)
	assert _label(nc) is None
	assert 'Board meeting' in _call(nc, last_modified='2027-01-04T08:15:31Z')


def test_an_unusable_last_modified_deletes_nothing():
	nc = _with(_vevent())
	for value in ('', 'yesterday', '2027-01-04T08:15:30'):
		assert 'Invalid last_modified' in _error(nc, last_modified=value)
	nc.last_modified = ''
	assert 'Nothing was deleted' in _error(nc)
	assert nc.writes == []


def test_the_result_says_who_is_told():
	assert _call(_with(_vevent(*BY_ME))).endswith(
		'The server sends a cancellation to alice@example.net, guest@elsewhere.example.')
	assert _call(_with(_vevent(*BY_ME, WEEKLY)), occurrence_start='2027-01-18').endswith(
		'The server sends an update to alice@example.net, guest@elsewhere.example.')
	assert _call(_with(_vevent(*BY_ALICE))).endswith('The server sends a decline to alice@example.net.')


def test_an_invitation_to_a_single_date_of_a_series_is_explained_not_tried():
	# Nextcloud fails with a server error on deleting it, whatever the answer to the invitation was
	date = 'RECURRENCE-ID;TZID=Europe/Berlin:20270111T090000'
	for people in (BY_ALICE, [line.replace('ACCEPTED', 'DECLINED') for line in BY_ALICE]):
		nc = _with(_vevent(*people, date))
		assert 'only one date of a recurring event' in _error(nc)
		assert nc.writes == []
	# these work: nothing is sent for a cancelled event, or one the user is not invited to
	for lines in ((*BY_ALICE, date, 'STATUS:CANCELLED'), (BY_ALICE[0], BY_ALICE[2], date)):
		nc = _with(_vevent(*lines))
		assert 'Deleted the event' in _call(nc)


def test_nobody_is_told_twice_that_an_invitation_was_declined():
	declined = [line.replace('ACCEPTED', 'DECLINED') for line in BY_ALICE]
	assert 'The server' not in _call(_with(_vevent(*declined)))
	assert 'The server' not in _call(_with(_vevent(*BY_ALICE, 'STATUS:CANCELLED')))


def test_only_the_organizer_raises_the_sequence():
	for people, sequence in ((BY_ME, 1), (BY_ALICE, 0)):
		nc = _with(_vevent(*people, WEEKLY))
		_call(nc, occurrence_start='2027-01-18')
		[series] = Calendar.from_ical(nc.writes[0][3]).walk('VEVENT')
		assert int(series.get('SEQUENCE', 0)) == sequence


def test_a_private_event_can_be_restored_but_an_occurrence_cannot():
	assert _classify(_with(_vevent())) == (ImpulseRadius.SELF, Reversibility.RECOVERABLE, 1, True)
	assert _classify(_with(_vevent(WEEKLY)), occurrence_start='2027-01-18') == (
		ImpulseRadius.SELF, Reversibility.IRREVERSIBLE, 1, True)


def test_messages_to_others_reach_outside_and_cannot_be_taken_back():
	assert _classify(_with(_vevent(*BY_ME))) == (ImpulseRadius.EXTERNAL, Reversibility.IRREVERSIBLE, 3, True)
	assert _classify(_with(_vevent(*BY_ALICE))) == (ImpulseRadius.EXTERNAL, Reversibility.IRREVERSIBLE, 2, True)


def test_a_calendar_somebody_else_owns_counts_everybody_involved():
	# the server sends the messages as the owner, whose addresses the user may not see
	nc = _with(_vevent(*BY_ALICE), owner=ALICES)
	assert _classify(nc) == (ImpulseRadius.EXTERNAL, Reversibility.IRREVERSIBLE, 4, True)
	assert 'may send a message' in _call(nc)
	assert _classify(_with(_vevent(), owner=ALICES))[0] == ImpulseRadius.INDIVIDUALS


def test_the_calendar_holding_the_event_counts_not_another_of_the_same_name():
	nc = _FakeNc(('Work', 'mine', MINE, {}), ('Work', 'alices', ALICES, {'e.ics': _ics(_vevent())}))
	assert _classify(nc)[0] == ImpulseRadius.INDIVIDUALS


def test_without_a_trash_bin_a_deletion_is_permanent():
	nc = _with(_vevent(), trash_seconds=0)
	assert _classify(nc) == (ImpulseRadius.SELF, Reversibility.IRREVERSIBLE, 1, True)
	assert _call(nc) == 'Deleted the event "Sync" on Monday, 2027-01-11. It cannot be restored: this server does not keep deleted events.'


def test_the_organizer_is_told_when_a_changed_occurrence_goes_with_a_declined_series():
	declined = [line.replace('ACCEPTED', 'DECLINED') for line in BY_ALICE]
	changed = _vevent(*declined, 'RECURRENCE-ID;TZID=Europe/Berlin:20270118T090000', start='20270119T140000')
	nc = _with(_vevent(*declined, WEEKLY), changed)
	assert _classify(nc, whole_series=True)[:2] == (ImpulseRadius.EXTERNAL, Reversibility.IRREVERSIBLE)
	assert _call(nc, whole_series=True).endswith('The server sends a decline to alice@example.net.')


def test_the_confirmation_names_the_event_and_who_is_told():
	assert _label(_with(_vevent(*BY_ALICE))) == {
		'event': 'Monday, 2027-01-11, 9:00 AM (Europe/Berlin): Sync', 'recipients': ['alice@example.net'],
	}
	assert _label(_with(_vevent(WEEKLY)), whole_series=True)['event'] == 'Monday, 2027-01-11, 9:00 AM (Europe/Berlin), the whole series: Sync'
	assert _label(_with(_vevent(WEEKLY)), occurrence_start='2027-01-18')['event'] == (
		'Monday, 2027-01-18, 9:00 AM (Europe/Berlin), only this occurrence: Sync')
	# Refused once confirmed, so it does not claim a choice nobody made
	assert _label(_with(_vevent(WEEKLY)))['event'] == 'Monday, 2027-01-11, 9:00 AM (Europe/Berlin), recurring event: Sync'


def test_the_confirmation_tells_events_of_one_day_apart():
	assert _label(_with(_vevent(start='20270111T150000')))['event'] == 'Monday, 2027-01-11, 3:00 PM (Europe/Berlin): Sync'
	floating = _vevent().replace(';TZID=Europe/Berlin', '')
	assert _label(_with(floating))['event'] == 'Monday, 2027-01-11, 9:00 AM: Sync'
	utc = floating.replace('T090000', 'T090000Z')
	assert _label(_with(utc))['event'] == 'Monday, 2027-01-11, 9:00 AM (UTC): Sync'
	all_day = _vevent(start='20270111').replace('DTSTART;TZID=Europe/Berlin', 'DTSTART;VALUE=DATE').replace('PT1H', 'P1D')
	assert _label(_with(all_day))['event'] == 'Monday, 2027-01-11: Sync'


if __name__ == '__main__':
	for name, test in list(globals().items()):
		if name.startswith('test_'):
			test()
			print('ok', name)
	print('PASS')
