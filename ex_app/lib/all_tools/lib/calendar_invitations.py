# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Finding the invitations in a calendar that the user has not answered."""
from typing import Any
from urllib.parse import unquote

import recurring_ical_events
from icalendar import Calendar

from ex_app.lib.all_tools.lib.calendar_search import (
	NAMESPACES,
	SearchBounds,
	_check_xml_size,
	_event_from_component,
	_parse_xml,
	_recurrence_metadata,
	_validate_expansion_limits,
	event_sort_key,
)

NEEDS_ACTION = 'NEEDS-ACTION'


def parse_user_addresses(xml_text: str) -> set[str]:
	"""The addresses an attendee can stand for the user with, from the user's DAV principal."""
	_check_xml_size(xml_text)
	hrefs = _parse_xml(xml_text).iterfind('.//c:calendar-user-address-set/d:href', NAMESPACES)
	return {normalized_address(href.text) for href in hrefs if href.text and href.text.strip()}


def normalized_address(address: str) -> str:
	"""Email addresses and principal paths compare without regard to case, encoding or a closing slash."""
	return unquote(address.strip()).rstrip('/').casefold()


def pending_invitations(
	icalendar_text: str,
	calendar_name: str,
	bounds: SearchBounds,
	addresses: set[str],
) -> list[dict[str, Any]]:
	"""The unanswered invitations in one calendar resource that take place within bounds.

	A series the user has not answered is one invitation, reported with its next occurrence, and so is a
	change to an occurrence and all following ones. Where only single occurrences are unanswered, such as
	a moved one, each of them is an invitation.
	"""
	calendar = Calendar.from_ical(icalendar_text)
	# Most events have no invitation to answer, and need no expansion to tell
	pending = [component for component in calendar.walk('VEVENT') if _is_pending(component, addresses)]
	if not pending:
		return []
	_validate_expansion_limits(calendar, bounds)
	recurrence = _recurrence_metadata(calendar)
	# The component without a RECURRENCE-ID holds the answer for the series as a whole
	whole_event = any(component.get('RECURRENCE-ID') is None for component in pending)

	occurrences = []
	for component in recurring_ical_events.of(calendar, components=['VEVENT']).between(bounds.start, bounds.end):
		if not _is_pending(component, addresses):
			continue
		event = _event_from_component(component, calendar_name, recurrence, [])
		if event is None:
			continue
		invitation = {'uid': event.pop('_uid'), **event, 'organizer': _organizer(component)}
		change = None if whole_event else _change_to_following(component)
		if change is not None:
			invitation['invited_to'] = 'this and all following occurrences'
		elif not whole_event:
			invitation['invited_to'] = 'only this occurrence'
		elif 'recurrence' in invitation:
			invitation['invited_to'] = 'the whole series'
		occurrences.append((invitation, change))
	occurrences.sort(key=lambda occurrence: event_sort_key(occurrence[0], bounds.start.tzinfo))

	invitations = []
	listed_changes = set()
	for invitation, change in occurrences:
		if change is not None:
			if change in listed_changes:
				continue
			listed_changes.add(change)
		invitations.append(invitation)
	return invitations[:1] if whole_event else invitations


def _change_to_following(component: Any) -> str | None:
	"""Which change to an occurrence and all following ones the component comes from, if any.

	Every occurrence such a change applies to carries the RECURRENCE-ID of the first one.
	"""
	recurrence_id = component.get('RECURRENCE-ID')
	if recurrence_id is None or str(recurrence_id.params.get('RANGE') or '').upper() != 'THISANDFUTURE':
		return None
	return recurrence_id.dt.isoformat()


def _is_pending(component: Any, addresses: set[str]) -> bool:
	organizer = component.get('ORGANIZER')
	if organizer is not None and _addresses_of(organizer) & addresses:
		return False
	answers = [
		# RFC 5545: an attendee without a PARTSTAT has not answered
		str(attendee.params.get('PARTSTAT') or NEEDS_ACTION).upper()
		for attendee in _as_list(component.get('ATTENDEE'))
		if _addresses_of(attendee) & addresses
	]
	# Someone invited under two addresses has answered once they did so with either
	return bool(answers) and all(answer == NEEDS_ACTION for answer in answers)


def _addresses_of(person: Any) -> set[str]:
	"""An attendee's or organizer's address, and the EMAIL some servers add to one that is not an email address"""
	addresses = {normalized_address(str(person))}
	email = person.params.get('EMAIL')
	if email:
		addresses.add(normalized_address(f'mailto:{email}'))
	return addresses


def _organizer(component: Any) -> dict[str, str] | None:
	organizer = component.get('ORGANIZER')
	if organizer is None:
		return None
	address = str(organizer)
	email = organizer.params.get('EMAIL') or (address[len('mailto:'):] if address.lower().startswith('mailto:') else '')
	return {'name': str(organizer.params.get('CN') or ''), 'email': str(email)}


def _as_list(value: Any) -> list:
	if value is None:
		return []
	return value if isinstance(value, list) else [value]
