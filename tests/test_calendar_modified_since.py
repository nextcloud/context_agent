# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""search_calendar_events: modified_since.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_modified_since.py

or via pytest when available. The CalDAV responses are built in the test.
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar_advanced_search  # noqa: E402
from ex_app.lib.all_tools.calendar_advanced_search import _process_calendar_response  # noqa: E402
from ex_app.lib.all_tools.lib.calendar_search import (  # noqa: E402
	CalendarCollection,
	calendar_query_body,
	parse_calendar_data,
	validate_search,
)

CALENDAR = CalendarCollection(name='Personal', href='/remote.php/dav/calendars/alice/personal/')


def _event(uid, summary, start):
	return (
		'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\n'
		f'UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:{start}\r\nDURATION:PT1H\r\n'
		f'SUMMARY:{summary}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
	)


def _response(href, calendar_data, last_modified):
	modified = f'<d:getlastmodified>{last_modified}</d:getlastmodified>' if last_modified else ''
	return (
		f'<d:response><d:href>{href}</d:href><d:propstat><d:prop>'
		f'<d:getetag>"{href}"</d:getetag>{modified}<c:calendar-data>{calendar_data}</c:calendar-data>'
		'</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
	)


def _multistatus(*responses):
	return (
		'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
		+ ''.join(responses)
		+ '</d:multistatus>'
	)


# Two events in December: the planning one last changed on 1 December, the review one on 14 December.
CALENDAR_XML = _multistatus(
	_response('/a/planning.ics', _event('planning', 'Planning', '20261216T090000Z'), 'Tue, 01 Dec 2026 10:00:00 GMT'),
	_response('/a/review.ics', _event('review', 'Review', '20261217T090000Z'), 'Mon, 14 Dec 2026 15:30:00 GMT'),
)


def _search(modified_since):
	bounds, _, groups, limit = validate_search(
		'2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z', None, None, 50, modified_since,
	)
	events, matches, failures, _ = _process_calendar_response(CALENDAR_XML, CALENDAR, bounds, groups, limit, 10_000)
	return [event['summary'] for event in events], matches, failures


def test_without_modified_since_every_event_in_the_range_is_found():
	assert _search(None) == (['Planning', 'Review'], 2, [])


def test_modified_since_leaves_out_events_last_changed_before_it():
	# 16:00 in Kyiv is 14:00 UTC, before the review was changed at 15:30 UTC
	assert _search('2026-12-14T16:00:00+02:00') == (['Review'], 1, [])


def test_an_event_changed_in_the_same_second_as_modified_since_is_kept():
	# the server stores whole seconds, so a change at 15:30:00.900 reads as 15:30:00
	assert _search('2026-12-14T15:30:00Z') == (['Review'], 1, [])
	assert _search('2026-12-14T15:30:00.400Z') == (['Review'], 1, [])
	assert _search('2026-12-14T15:30:01Z') == ([], 0, [])


def test_modified_since_needs_a_utc_offset():
	try:
		validate_search('2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z', None, None, 50, '2026-12-14T16:00:00')
	except ValueError as e:
		assert 'modified_since' in str(e)
	else:
		raise AssertionError('a modified_since without an offset was accepted')


def test_a_resource_without_a_last_modified_time_is_kept():
	xml = _multistatus(_response('/a/x.ics', _event('x', 'X', '20261216T090000Z'), None))
	since = datetime(2026, 12, 14, tzinfo=timezone.utc)
	resources, failed, truncated = parse_calendar_data(xml, since)
	assert ([r.last_modified for r in resources], failed, truncated) == ([None], 0, False)


def test_each_event_says_when_the_server_last_stored_it():
	bounds, _, groups, limit = validate_search('2026-12-01T00:00:00Z', '2027-01-01T00:00:00Z', None, None, 50)
	events, *_ = _process_calendar_response(CALENDAR_XML, CALENDAR, bounds, groups, limit, 10_000)
	assert [(e['summary'], e['last_modified']) for e in events] == [
		('Planning', '2026-12-01T10:00:00+00:00'),
		('Review', '2026-12-14T15:30:00+00:00'),
	]


def test_the_tool_reports_a_modified_since_without_an_offset_before_any_request():
	async def run():
		# no request may be made, so a bare object stands in for the Nextcloud client
		tools = {t.name: t for t in await calendar_advanced_search.get_tools(object())}
		return await tools['search_calendar_events'].coroutine(
			range_start='2026-12-01T00:00:00Z', range_end='2027-01-01T00:00:00Z', modified_since='yesterday',
		)

	result = asyncio.run(run())
	assert result['complete'] is False
	assert result['failures'][0]['stage'] == 'input_validation'
	assert 'modified_since' in result['failures'][0]['error']


def test_the_query_asks_for_the_last_modified_time():
	start = datetime(2026, 12, 1, tzinfo=timezone.utc)
	bounds, *_ = validate_search(start.isoformat(), (start + timedelta(days=7)).isoformat(), None, None, 50)
	assert '<d:getlastmodified />' in calendar_query_body(bounds)


if __name__ == '__main__':
	for name, test in list(globals().items()):
		if name.startswith('test_'):
			test()
			print('ok', name)
