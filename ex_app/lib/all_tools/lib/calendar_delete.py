# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What deleting a calendar event, or one occurrence of it, removes and who is told about it."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote
from xml.sax.saxutils import escape

import recurring_ical_events
from icalendar import Calendar

from ex_app.lib.all_tools.lib.calendar_search import (
	CALDAV_NAMESPACE,
	DAV_NAMESPACE,
	NAMESPACES,
	SearchBounds,
	_check_xml_size,
	_last_modified,
	_parse_xml,
	_validate_expansion_limits,
)

ADDRESSES_PROPFIND = (
	f'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="{DAV_NAMESPACE}" xmlns:c="{CALDAV_NAMESPACE}">'
	'<d:prop><c:calendar-user-address-set/></d:prop></d:propfind>'
)

TRASH_BIN_PROPFIND = (
	f'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="{DAV_NAMESPACE}" xmlns:nc="http://nextcloud.com/ns">'
	'<d:prop><nc:trash-bin-retention-duration/></d:prop></d:propfind>'
)


@dataclass(frozen=True)
class StoredEvent:
	"""A calendar resource holding one event: a single one, or a series with its changed occurrences."""
	href: str
	etag: str
	data: str
	# When the server last stored it, if it said so
	last_modified: datetime | None

	@property
	def components(self) -> list:
		return Calendar.from_ical(self.data).walk('VEVENT')

	@property
	def main(self) -> Any:
		"""The component describing the event as a whole, or the only occurrence the user was invited to"""
		components = self.components
		return next((c for c in components if c.get('RECURRENCE-ID') is None), components[0])

	@property
	def recurring(self) -> bool:
		return len(self.components) > 1 or self.main.get('RRULE') is not None or self.main.get('RDATE') is not None


def event_query(uid: str) -> str:
	return (
		f'<?xml version="1.0" encoding="utf-8"?><c:calendar-query xmlns:d="{DAV_NAMESPACE}" xmlns:c="{CALDAV_NAMESPACE}">'
		'<d:prop><d:getetag/><d:getlastmodified/><c:calendar-data/></d:prop>'
		'<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"><c:prop-filter name="UID">'
		f'<c:text-match collation="i;octet">{escape(uid)}</c:text-match>'
		'</c:prop-filter></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>'
	)


def parse_events(xml_text: str, uid: str) -> list[StoredEvent]:
	"""The events with exactly this uid; the server's text match also finds longer ones containing it."""
	_check_xml_size(xml_text)
	events = []
	for response in _parse_xml(xml_text).iterfind('d:response', NAMESPACES):
		data = response.findtext('.//c:calendar-data', '', NAMESPACES)
		if not data:
			continue
		event = StoredEvent(
			href=response.findtext('d:href', '', NAMESPACES).strip(),
			etag=response.findtext('.//d:getetag', '', NAMESPACES).strip(),
			data=data,
			last_modified=_last_modified(response),
		)
		if any(str(component.get('UID')) == uid for component in event.components):
			events.append(event)
	return events


def require_unchanged(event: StoredEvent, last_modified: str) -> None:
	"""ValueError unless the event is still the version that search_calendar_events returned with this last_modified."""
	try:
		expected = datetime.fromisoformat(last_modified.strip())
	except ValueError:
		expected = None
	if expected is None or expected.tzinfo is None:
		raise ValueError(
			f"Invalid last_modified {last_modified!r}: pass it exactly as search_calendar_events returns it for the event,"
			" e.g. '2027-01-04T08:15:30+00:00'. Nothing was deleted."
		)
	if event.last_modified != expected:
		raise ValueError(
			'The event is not the version that was looked up: it was changed since. Nothing was deleted. Look it up again'
			' with search_calendar_events, and tell the user if it is no longer the event they meant.'
		)


def parse_addresses(xml_text: str) -> set[str]:
	_check_xml_size(xml_text)
	hrefs = _parse_xml(xml_text).iterfind('.//c:calendar-user-address-set/d:href', NAMESPACES)
	return {_normalized(href.text) for href in hrefs if href.text and href.text.strip()}


def trash_bin_seconds(xml_text: str) -> int:
	"""How long the calendar trash bin keeps a deleted event; 0 when it does not, or the server does not say."""
	_check_xml_size(xml_text)
	text = _parse_xml(xml_text).findtext('.//{http://nextcloud.com/ns}trash-bin-retention-duration', '').strip()
	return int(text) if text.isdigit() else 0


def find_occurrence(event: StoredEvent, occurrence_start: str) -> Any:
	"""The occurrence starting at occurrence_start, with its RECURRENCE-ID; ValueError unless there is exactly one.

	A time without a UTC offset is read as the event's own local time, and a date matches the occurrence on that day.
	"""
	try:
		wanted = datetime.fromisoformat(occurrence_start.strip())
	except ValueError:
		raise ValueError(
			f"Invalid occurrence_start {occurrence_start!r}: pass the start of the occurrence as search_calendar_events"
			" returns it, e.g. '2027-01-11T09:00:00+01:00'"
		) from None
	date_only = len(occurrence_start.strip()) <= len('2027-01-11')
	# Wide enough for any timezone the event may be in
	middle = wanted if wanted.tzinfo else wanted.replace(tzinfo=timezone.utc)
	bounds = SearchBounds(start=middle - timedelta(days=2), end=middle + timedelta(days=2))
	calendar = Calendar.from_ical(event.data)
	_validate_expansion_limits(calendar, bounds)

	def matches(start: date | datetime) -> bool:
		if not isinstance(start, datetime):
			return start == wanted.date()
		if date_only:
			return start.date() == wanted.date()
		if wanted.tzinfo is None or start.tzinfo is None:
			return start.replace(tzinfo=None) == wanted.replace(tzinfo=None)
		return start == wanted

	found = [
		component
		for component in recurring_ical_events.of(calendar, components=['VEVENT']).between(bounds.start, bounds.end)
		if matches(component['DTSTART'].dt)
	]
	if not found:
		raise ValueError(
			f"The event has no occurrence starting at {occurrence_start}; look its occurrences up with search_calendar_events"
		)
	if len(found) > 1:
		raise ValueError(f"The event has {len(found)} occurrences on {occurrence_start}; pass the start time as well")
	return found[0]


def without_occurrence(event: StoredEvent, occurrence: Any, increase_sequence: bool) -> str | None:
	"""The event's iCalendar data with this occurrence taken out, or None if no other occurrence is left."""
	calendar = Calendar.from_ical(event.data)
	series = next((c for c in calendar.walk('VEVENT') if c.get('RECURRENCE-ID') is None), None)
	recurrence_id = occurrence.get('RECURRENCE-ID')
	if series is None or recurrence_id is None or recurrence_id.params.get('RANGE'):
		raise ValueError('This occurrence cannot be deleted on its own here; it has to be done in the Calendar app')

	original = recurrence_id.dt
	calendar.subcomponents = [
		component for component in calendar.subcomponents
		if component.name != 'VEVENT' or component.get('RECURRENCE-ID') is None or component['RECURRENCE-ID'].dt != original
	]
	# An EXDATE has to be in the form of the DTSTART, down to the timezone
	start = series['DTSTART']
	if isinstance(original, datetime) and original.tzinfo is not None and start.dt.tzinfo is not None:
		original = original.astimezone(start.dt.tzinfo)
	# Not the name icalendar knows the timezone by: clients look it up among the event's own VTIMEZONEs
	timezone_name = start.params.get('TZID')
	series.add('EXDATE', original, parameters={'TZID': timezone_name} if timezone_name else None)
	if increase_sequence:
		sequence = int(series.get('SEQUENCE', 0)) + 1
		series.pop('SEQUENCE', None)
		series.add('SEQUENCE', sequence)
	for name in ('DTSTAMP', 'LAST-MODIFIED'):
		series.pop(name, None)
		series.add(name, datetime.now(timezone.utc))

	if next(iter(recurring_ical_events.of(calendar, components=['VEVENT']).all()), None) is None:
		return None
	return calendar.to_ical().decode()


def is_organizer(event: StoredEvent, owner_addresses: set[str]) -> bool:
	organizer = event.main.get('ORGANIZER')
	return organizer is not None and _normalized(organizer) in owner_addresses


def is_single_date_invitation(event: StoredEvent, owner_addresses: set[str] | None) -> bool:
	"""Whether the calendar's owner was invited to single dates of a series only, so the series itself is not stored.

	Nextcloud cannot delete such an event: working out the decline to send fails with a server error.
	"""
	if any(component.get('RECURRENCE-ID') is None for component in event.components):
		return False
	return not is_organizer(event, owner_addresses or set()) and bool(people_told(event, owner_addresses))


def people_told(event: StoredEvent, owner_addresses: set[str] | None) -> list[str]:
	"""Whom the server sends a message when the event is deleted from the calendar of the user with these addresses.

	Everybody invited if that user organizes the event, else the organizer, if the user was invited. When the
	addresses are not known (None), anybody involved may be told.
	"""
	told = {}
	cancelled = all(str(component.get('STATUS') or '').upper() == 'CANCELLED' for component in event.components)
	for component in event.components:
		organizer = component.get('ORGANIZER')
		if organizer is None:
			continue
		attendees = component.get('ATTENDEE') or []
		attendees = attendees if isinstance(attendees, list) else [attendees]
		if owner_addresses is None:
			people = [organizer, *attendees]
		elif _normalized(organizer) in owner_addresses:
			people = [attendee for attendee in attendees if _normalized(attendee) not in owner_addresses]
		else:
			own = [attendee for attendee in attendees if _normalized(attendee) in owner_addresses]
			declined = all(str(attendee.params.get('PARTSTAT') or '').upper() == 'DECLINED' for attendee in own)
			# Who declined already has nothing more to say, and a cancelled event needs no answer. But the
			# server sends one for every changed occurrence that goes, whatever the answer to it was.
			changed_occurrence = component.get('RECURRENCE-ID') is not None
			people = [organizer] if own and not cancelled and (changed_occurrence or not declined) else []
		for person in people:
			told.setdefault(_normalized(person), _email(person))
	return list(told.values())


def deletion_summary(
	title: str, day: str, *, whole_series: bool, occurrence: bool, restorable: bool, told: list[str], organizer: bool | None,
) -> str:
	"""What was deleted and who hears about it, for the model to tell the user.

	organizer is whether the user organizes the event, or None in a calendar somebody else owns.
	"""
	if occurrence:
		summary = f'Deleted the occurrence of "{title}" on {day}; the rest of the series stays.'
	else:
		what = f'the whole series "{title}", which started' if whole_series else f'the event "{title}"'
		kept = 'The calendar trash bin keeps it for a while.' if restorable else (
			'It cannot be restored: this server does not keep deleted events.'
		)
		summary = f'Deleted {what} on {day}. {kept}'
	if told:
		names = ', '.join(told)
		if organizer is None:
			summary += f' The server may send a message about it to {names}.'
		elif organizer:
			summary += f" The server sends {'an update' if occurrence else 'a cancellation'} to {names}."
		else:
			summary += f' The server sends a decline to {names}.'
	return summary


def _normalized(address: Any) -> str:
	"""Email addresses and principal paths compare without regard to case, encoding or a closing slash."""
	return unquote(str(address).strip()).rstrip('/').casefold()


def _email(person: Any) -> str:
	address = str(person)
	return address[len('mailto:'):] if address.lower().startswith('mailto:') else str(person.params.get('CN') or address)
