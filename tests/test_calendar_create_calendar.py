# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""create_calendar: what is sent to the server, and when nothing is created.

Run standalone:

	PYTHONPATH=. python tests/test_calendar_create_calendar.py

or via pytest when available. The CalDAV server is a fake answering in the shape Nextcloud does.
"""
import asyncio
import os
import sys
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import calendar  # noqa: E402

DAV = '/remote.php/dav'
ME = f'{DAV}/principals/users/me/'
CALENDAR = '<d:collection/><c:calendar/>'
# How Nextcloud lists a calendar in the trash bin
DELETED = '<d:collection/><x:deleted-calendar xmlns:x="http://nextcloud.com/ns"/>'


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
	"""calendars: (name, resource type, component) of what is in the calendar home"""

	def __init__(self, calendars=(('Personal', CALENDAR, 'VEVENT'),), status=201):
		self.calendars = calendars
		self.status = status
		self.created = []

	async def request(self, method, url, headers=None, data=None):
		if method == 'MKCALENDAR':
			self.created.append((url, ET.fromstring(data)))
			return SimpleNamespace(status_code=self.status, text='')
		assert method == 'PROPFIND', method
		if url == '/':
			body = _multistatus((f'{DAV}/', f'<d:current-user-principal><d:href>{ME}</d:href></d:current-user-principal>'))
		elif url == '/principals/users/me/':
			body = _multistatus((ME, f'<c:calendar-home-set><d:href>{DAV}/calendars/me/</d:href></c:calendar-home-set>'))
		else:
			assert url == '/calendars/me/', url
			body = _multistatus((f'{DAV}/calendars/me/', '<d:resourcetype><d:collection/></d:resourcetype>'), *(
				(f'{DAV}/calendars/me/{i}/', (
					f'<d:displayname>{escape(name)}</d:displayname><d:resourcetype>{kind}</d:resourcetype>'
					f'<c:supported-calendar-component-set><c:comp name="{component}"/></c:supported-calendar-component-set>'
				)) for i, (name, kind, component) in enumerate(self.calendars)
			))
		return SimpleNamespace(status_code=207, text=body)


def _create(dav, name, contains='events', color=None):
	cfg = SimpleNamespace(endpoint='http://nc', dav_endpoint=f'http://nc{DAV}')
	nc = SimpleNamespace(_session=SimpleNamespace(adapter_dav=dav, cfg=cfg))
	return asyncio.run(calendar._create_calendar(nc, name, contains, color))


def _error(dav, *args, **kwargs):
	try:
		_create(dav, *args, **kwargs)
	except Exception as e:
		return str(e)
	raise AssertionError('expected an error')


def _sent(dav):
	(url, body), = dav.created
	assert body.tag == '{urn:ietf:params:xml:ns:caldav}mkcalendar'
	return url, {
		'name': body.findtext('.//{DAV:}displayname'),
		'color': body.findtext('.//{http://apple.com/ns/ical/}calendar-color'),
		'components': [c.get('name') for c in body.iter('{urn:ietf:params:xml:ns:caldav}comp')],
	}


def test_creates_an_event_calendar_by_default():
	dav = _FakeDav()
	assert _create(dav, 'Work') == {'created': 'Work', 'contains': 'events'}
	url, sent = _sent(dav)
	assert sent == {'name': 'Work', 'color': None, 'components': ['VEVENT']}
	assert url.startswith('/calendars/me/') and url.endswith('/') and url.count('/') == 4, url


def test_creates_task_lists_and_mixed_calendars():
	for contains, components in (('tasks', ['VTODO']), ('events_and_tasks', ['VEVENT', 'VTODO'])):
		dav = _FakeDav()
		_create(dav, 'Shopping', contains, '#Ff8800')
		assert _sent(dav)[1] == {'name': 'Shopping', 'color': '#Ff8800', 'components': components}


def test_name_is_escaped_and_not_part_of_the_address():
	name = 'R&D <Übung> 👨\u200d👩\u200d👧 / ../inbox'
	dav = _FakeDav()
	assert _create(dav, f'  {name}\n')['created'] == name
	url, sent = _sent(dav)
	assert sent['name'] == name
	assert 'inbox' not in url


def test_refuses_the_name_of_an_existing_calendar_or_task_list():
	for name, component in (('Personal', 'VEVENT'), ('Shopping', 'VTODO')):
		dav = _FakeDav([(name, CALENDAR, component)])
		assert f"named '{name}' already exists" in _error(dav, name.upper())
		assert dav.created == []


def test_name_of_a_calendar_in_the_trash_bin_is_free():
	dav = _FakeDav([('Work', DELETED, 'VEVENT')])
	_create(dav, 'Work')
	assert len(dav.created) == 1


def test_invalid_input_is_refused_before_anything_is_created():
	for args, message in (
		((' \n ',), 'needs a name'),
		(('x' * 256,), 'too long'),
		(('a\x00b',), 'control characters'),
		(('Work', 'events', 'red'), 'not a hex color'),
		(('Work', 'events', '#12345"'), 'not a hex color'),
	):
		dav = _FakeDav()
		assert message in _error(dav, *args), args
		assert dav.created == []


def test_server_refusals_are_explained():
	assert 'Try again in an hour' in _error(_FakeDav(status=429), 'Work')
	assert 'maximum number of calendars' in _error(_FakeDav(status=403), 'Work')
	assert '500' in _error(_FakeDav(status=500), 'Work')


if __name__ == '__main__':
	for test_name, test in list(globals().items()):
		if test_name.startswith('test_'):
			test()
			print('ok', test_name)
	print('PASS')
