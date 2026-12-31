# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import re
import time
import uuid
from datetime import date, datetime, timezone, timedelta
from typing import Optional
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from niquests import ConnectionError, Timeout
import pytz
from icalendar import Calendar as ICalCalendar, Event as ICalendarEvent, vCalAddress, vRecur, vText
from ics import Calendar, Todo
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp
import xml.etree.ElementTree as ET
import vobject

from ex_app.lib.all_tools.calendar_advanced_search import (
	MAX_CONCURRENT_CALENDAR_QUERIES,
	_apply_calendar_limit,
	_calendar_report,
	_calendars_of_principal,
	_current_user_principal,
	_failure_entry,
	_same_origin_dav_path,
)
from ex_app.lib.all_tools.lib.audience import principal_radius
from ex_app.lib.all_tools.lib.calendar_invitations import normalized_address, parse_user_addresses, pending_invitations
from ex_app.lib.all_tools.lib.calendar_search import (
	MAX_RANGE_DAYS,
	MAX_RESULT_LIMIT,
	CalendarCollection,
	SearchBounds,
	_timezone_name,
	calendar_query_body,
	event_sort_key,
	parse_calendar_data,
)
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, confirmation_display, destructive, impulse, item_count, read_only, reversibility
from ex_app.lib.all_tools.lib.calendar_delete import (
	ADDRESSES_PROPFIND,
	TRASH_BIN_PROPFIND,
	StoredEvent,
	deletion_summary,
	event_query,
	find_occurrence,
	is_organizer,
	is_single_date_invitation,
	parse_addresses,
	parse_events,
	people_told,
	require_unchanged,
	trash_bin_seconds,
	without_occurrence,
)
from ex_app.lib.all_tools.lib.tz import get_timezone, profile_timezone, user_timezone, user_timezone_async, weekday_date
from ex_app.lib.all_tools.lib.freebusy_finder import find_available_slots, freebusy_range
from ex_app.lib.all_tools.lib.session import nc_dav_request
from ex_app.lib.nc_clients import sync_client


EMAIL_ADDRESS = re.compile(r'[^\s@:;,<>"]+@[^\s@:;,<>"]+')

# What the Calendar app offers; an event repeating every hour or minute is a mistake
EVENT_FREQUENCIES = ('DAILY', 'WEEKLY', 'MONTHLY', 'YEARLY')
RULE_EXAMPLE = "use e.g. 'FREQ=WEEKLY;BYDAY=TH'"


def event_recurrence(rule: str, start: date | datetime, tz) -> vRecur:
	"""The RRULE of an event starting at start: a date for an all-day event, else a datetime localized to tz.

	Raises ValueError, worded for the model, unless rule is an RFC 5545 RRULE that start
	fits. RFC 5545 counts the start as the first occurrence even where the rule would not
	produce it, so a rule for every Thursday starting on a Friday puts the first meeting
	on a Friday -- what a wrong weekday for start_date would do.
	"""
	recur = _parse_recurrence_rule(rule)
	timed = isinstance(start, datetime)
	if 'UNTIL' in recur:
		recur['UNTIL'] = [_recurrence_until(recur['UNTIL'][0], timed, tz)]

	# dateutil catches the combinations the parser lets through. A rule that never occurs
	# (February 30th) has it look up to the year 9999 for the first occurrence: a couple of
	# seconds at worst, in the worker thread the tool runs in.
	first_start = start if timed else datetime(start.year, start.month, start.day)
	try:
		first = next(iter(rrulestr(recur.to_ical().decode(), dtstart=first_start)), None)
	except (ValueError, TypeError) as exc:
		raise ValueError(f"recurrence_rule {rule!r} is not a valid RRULE ({exc}); {RULE_EXAMPLE}") from None
	if first is None:
		raise ValueError(
			f"recurrence_rule {rule!r} does not fall on any day from the start, {weekday_date(start)}, on;"
			" check UNTIL and the BY parts"
		)
	if first != first_start:
		if timed:
			raise ValueError(
				f"The event would start on {weekday_date(start)} at {start:%H:%M}, but recurrence_rule {rule!r}"
				f" first falls on {weekday_date(first)} at {first:%H:%M}. The start is the first occurrence, so"
				" start_date and start_time have to be a day and time the rule falls on; check its weekday and time."
			)
		raise ValueError(
			f"The event would start on {weekday_date(start)}, but recurrence_rule {rule!r} first falls on"
			f" {weekday_date(first)}. The start is the first occurrence, so start_date has to be a day the rule"
			" falls on; check its weekday."
		)
	return recur


def _parse_recurrence_rule(rule: str) -> vRecur:
	"""rule as an RRULE value; ValueError unless RFC 5545 and the Calendar app allow it."""
	text = rule.strip().strip(';')
	if text[:6].upper() == 'RRULE:':
		text = text[6:]
	try:
		recur = vRecur.from_ical(text)
	except ValueError as exc:
		raise ValueError(f"recurrence_rule {rule!r} is not an RFC 5545 RRULE ({exc}); {RULE_EXAMPLE}") from None
	frequency = (recur.get('FREQ') or [None])[0]
	if frequency not in EVENT_FREQUENCIES:
		raise ValueError(
			f"recurrence_rule {rule!r} needs FREQ set to one of {', '.join(EVENT_FREQUENCIES)}; {RULE_EXAMPLE}"
		)
	if 'COUNT' in recur and 'UNTIL' in recur:
		raise ValueError(f"recurrence_rule {rule!r} has both COUNT and UNTIL; RFC 5545 allows one of them")
	if any(interval < 1 for interval in recur.get('INTERVAL', [])):
		raise ValueError(f"recurrence_rule {rule!r} needs an INTERVAL of 1 or more")
	# dateutil takes these, but RFC 5545 numbers weekdays (1MO, -1FR) within a month or year only
	if frequency not in ('MONTHLY', 'YEARLY') and any(day[:-2] for day in recur.get('BYDAY', [])):
		raise ValueError(f"recurrence_rule {rule!r} numbers a weekday in BYDAY, which needs FREQ=MONTHLY or YEARLY")
	return recur


def _recurrence_until(value: date | datetime, timed: bool, tz) -> date | datetime:
	"""UNTIL in the form RFC 5545 asks for: in UTC for an event with times, a date for an all-day one."""
	if not timed:
		if isinstance(value, datetime):
			return (value.astimezone(tz) if value.tzinfo is not None else value).date()
		return value
	if isinstance(value, datetime):
		moment = value if value.tzinfo is not None else tz.localize(value)
	else:
		# a bare date: the event may still take place on that day
		moment = tz.localize(datetime(value.year, value.month, value.day, 23, 59, 59))
	return moment.astimezone(pytz.UTC)


def _matching_vtodos(ical_data: str, task_uid: str):
	"""(parsed calendar, VTODO components carrying task_uid), or None.

	A recurring task stores one master VTODO (with the RRULE) plus one
	exception VTODO per moved occurrence, all sharing the UID. Parse with
	icalendar: ics.Calendar.todos keeps a single todo per UID, so an update
	written through it reaches only one component — the caldav client then
	merges it into the series, and the master keeps its old title, dates
	and status while the tool reports success.
	"""
	parsed_cal = ICalCalendar.from_ical(ical_data)
	matches = [
		component
		for component in parsed_cal.walk('VTODO')
		if str(component.get('uid', '')) == task_uid
	]
	return (parsed_cal, matches) if matches else None


def _set_property(component, name: str, value) -> None:
	"""Replace a single-valued property (or set it when absent)."""
	if name in component:
		del component[name]
	component.add(name, value)


def _rewrite_temporal(component, name: str, value) -> None:
	"""Replace a temporal property, keeping parameters such as
	RANGE=THISANDFUTURE that a delete-and-re-add would drop. VALUE and TZID
	are not carried over: they are derived from the new value."""
	if name not in component:
		return
	extra = {key: val for key, val in component[name].params.items() if key not in ('VALUE', 'TZID')}
	del component[name]
	component.add(name, value)
	for key, val in extra.items():
		component[name].params[key] = val


def _shift_temporal(component, name: str, delta) -> None:
	"""Shift a temporal property by a delta."""
	if name not in component:
		return
	_rewrite_temporal(component, name, component.decoded(name) + delta)


def _wall_shift(value, delta, tz):
	"""A temporal value shifted by a wall-clock delta measured in the series
	timezone: the wall clock moves by the delta whatever the storage offset
	does across a daylight-saving transition, and the value keeps its own
	timezone representation. A date promotes to a datetime first — plain
	date arithmetic would truncate the sub-day part of the delta."""
	if isinstance(value, datetime):
		if value.tzinfo is None:
			return value + delta
		wall = value.astimezone(tz).replace(tzinfo=None) + delta
		try:
			shifted = tz.localize(wall, is_dst=None)
		except pytz.exceptions.AmbiguousTimeError:
			# a repeated clock time resolves to the first instant it names
			# (RFC 5545), which is the daylight-saving one on a fall-back
			shifted = tz.localize(wall, is_dst=True)
		except pytz.exceptions.NonExistentTimeError:
			shifted = tz.localize(wall, is_dst=False)
		return shifted.astimezone(value.tzinfo)
	return datetime.combine(value, datetime.min.time()) + delta


def _local_naive(value, tz) -> datetime:
	"""Wall clock of a temporal value in the series timezone, as a naive
	datetime. Recurrence positions live in wall-clock time: arithmetic in
	this space is immune to daylight-saving transitions, unlike the
	absolute-time arithmetic aware values would measure."""
	if not isinstance(value, datetime):
		return datetime.combine(value, datetime.min.time())
	if value.tzinfo is None:
		return value
	return value.astimezone(tz).replace(tzinfo=None)


def _match_type(value, reference, tz):
	"""value converted to the value type of reference: a plain date when the
	reference is one, a localized datetime when it is not. RFC 5545 wants
	DTSTART, DUE and RECURRENCE-ID of a series in one type, and CalDAV
	rejects mixed components with a 415."""
	reference_is_date = not isinstance(reference, datetime)
	if isinstance(value, datetime):
		if reference_is_date:
			if value.tzinfo is not None:
				return value.astimezone(tz).date()
			return value.date()
		if value.tzinfo is None:
			return tz.localize(value)
		return value
	if reference_is_date:
		return value
	return tz.localize(datetime.combine(value, datetime.min.time()))


def _series_positions(rrule_str: str, anchor: datetime, low: datetime, high: datetime, tz):
	"""Positions the series rule generates within [low, high] — the positions
	the recurrence id of an exception can attach to. Empty when the rule
	cannot be expanded (the caller then leaves ids untouched). An aware UTC
	UNTIL is rewritten into the series wall frame first: dateutil refuses a
	timezone-free expansion otherwise, and ordering wall clocks through one
	timezone is the same ordering as the absolute instants."""
	until_utc = re.search(r'UNTIL=(\d{8}T\d{6})Z', rrule_str)
	if until_utc:
		cutoff = pytz.UTC.localize(datetime.strptime(until_utc.group(1), '%Y%m%dT%H%M%S'))
		wall = cutoff.astimezone(tz).strftime('%Y%m%dT%H%M%S')
		rrule_str = rrule_str[:until_utc.start(1)] + wall + rrule_str[until_utc.end(1) + 1:]
	# a date-only cutoff includes its whole final day — expanding it as
	# midnight would drop a timed occurrence landing later that day, while
	# the saved rule (converted to the day's end) keeps it
	until_date = re.search(r'UNTIL=(\d{8})(?!T)', rrule_str)
	if until_date:
		rrule_str = rrule_str[:until_date.start(1)] + until_date.group(1) + 'T235959' + rrule_str[until_date.end(1):]
	try:
		return rrulestr(rrule_str, dtstart=anchor).between(low, high, inc=True)
	except (ValueError, TypeError):
		return []


def _clock(moment: datetime) -> str:
	"""3:00 PM, the form schedule_event takes times in, independent of the server's locale"""
	return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def _when(start: date | datetime, end: date | datetime, tz) -> str:
	"""When an event takes place, with weekdays, so a wrong day shows in what the model tells the user.

	start and end are the start and end times, or the first and last day of an all-day event.
	"""
	if not isinstance(start, datetime):
		if start == end:
			return f"on {weekday_date(start)}, all day"
		return f"from {weekday_date(start)} to {weekday_date(end)}, all day"
	if start.date() == end.date():
		return f"on {weekday_date(start)}, {_clock(start)} to {_clock(end)} ({tz.zone})"
	return f"from {weekday_date(start)}, {_clock(start)} to {weekday_date(end)}, {_clock(end)} ({tz.zone})"


def _invitations_in_response(
	xml_text: str, calendar: CalendarCollection, bounds: SearchBounds, addresses: set[str],
) -> tuple[list[dict], list[dict]]:
	"""The unanswered invitations in a calendar's REPORT response, and what of it could not be read."""
	resources, unreadable, truncated = parse_calendar_data(xml_text)
	invitations = []
	for resource in resources:
		try:
			invitations.extend(pending_invitations(resource.data, calendar.name, bounds, addresses))
		except Exception:
			# One malformed event must not hide the invitations next to it
			unreadable += 1
	failures = []
	if unreadable:
		failures.append({'calendar': calendar.name, 'error': 'Some events could not be read', 'count': unreadable})
	if truncated:
		failures.append({'calendar': calendar.name, 'error': 'The calendar has too many events to check all of them'})
	return invitations, failures


async def _pending_invitations(nc: AsyncNextcloudApp, now: datetime) -> dict:
	# All-day events and those without a timezone take place in the user's
	profile_tz = profile_timezone(await user_timezone_async(nc))
	start = now.astimezone(ZoneInfo(profile_tz.zone) if profile_tz else timezone.utc)
	bounds = SearchBounds(start=start, end=start + timedelta(days=MAX_RANGE_DAYS))
	principal, principal_xml = await _current_user_principal(nc)
	addresses = parse_user_addresses(principal_xml)
	calendars, uninspected = await _calendars_of_principal(nc, principal_xml, subscriptions=False)
	# Invitations are delivered to the user's own calendars. A calendar shared with the user can hold the
	# organizer's copy of the same event, which is not the one the user answers.
	calendars = [calendar for calendar in calendars if normalized_address(calendar.owner) == normalized_address(principal)]
	calendars, limit_failure = _apply_calendar_limit(calendars)
	failures = [limit_failure] if limit_failure else []
	if uninspected:
		failures.append({'error': 'Some calendars could not be inspected', 'count': uninspected})

	# The server takes those events to be in UTC, so it is asked for a day more on either side
	margin = timedelta(days=1)
	query = calendar_query_body(SearchBounds(start=bounds.start - margin, end=bounds.end + margin))
	semaphore = asyncio.Semaphore(MAX_CONCURRENT_CALENDAR_QUERIES)

	async def check(calendar):
		async with semaphore:
			try:
				xml_text = await _calendar_report(nc, calendar, query)
				# Parsing and expanding recurrences is synchronous
				return await asyncio.to_thread(_invitations_in_response, xml_text, calendar, bounds, addresses)
			except Exception as e:
				return [], [{'calendar': calendar.name, **_failure_entry('calendar_query', e)}]

	invitations = []
	for found, failed in await asyncio.gather(*(check(calendar) for calendar in calendars)):
		invitations.extend(found)
		failures.extend(failed)
	invitations.sort(key=lambda invitation: event_sort_key(invitation, bounds.start.tzinfo))

	result = {
		'checked_from': bounds.start.isoformat(timespec='seconds'),
		'checked_until': bounds.end.isoformat(timespec='seconds'),
		'total': len(invitations),
		'invitations': invitations[:MAX_RESULT_LIMIT],
	}
	if failures:
		result['failures'] = failures
		result['warning'] = 'Not every event could be checked, so there may be more unanswered invitations.'
	if not any(address.startswith('mailto:') for address in addresses):
		result['note'] = (
			'The user has no email address in their Nextcloud profile. Invitations go to email addresses,'
			' so they cannot be recognized as addressed to the user.'
		)
	return result


async def get_tools(nc: AsyncNextcloudApp):
	# Shared with all calendar tools of the user, and closed together with nc
	ncSync = await sync_client(nc)

	CALENDAR_PROPFIND = (
		'<?xml version="1.0" encoding="UTF-8"?>'
		'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
		'<d:prop><d:displayname/><d:owner/><oc:invite/></d:prop>'
		'</d:propfind>'
	)

	async def calendar_radius(calendar_name):
		"""Who can reach this calendar: is it shared out, or owned by somebody else?

		Calendars are not private by default -- one can be shared with a user, a group
		or a team, and one shared with the current user is owned by somebody who sees
		everything put into it. Both are read off the calendar's DAV properties.
		"""
		user_id = await nc.user
		response = await nc_dav_request(
			nc,
			'PROPFIND',
			f"{nc.app_cfg.endpoint}/remote.php/dav/calendars/{user_id}/",
			headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
			data=CALENDAR_PROPFIND,
		)
		for entry in ET.fromstring(response.text).findall('{DAV:}response'):
			displayname = entry.find('.//{DAV:}displayname')
			if displayname is None or displayname.text != calendar_name:
				continue
			return entry_radius(entry, user_id)
		raise ValueError(f'No calendar named {calendar_name!r}')

	def entry_radius(entry, user_id):
		"""Who can reach the calendar this CALENDAR_PROPFIND response entry describes."""
		radius = ImpulseRadius.SELF
		owner = entry.find('.//{DAV:}owner/{DAV:}href')
		if owner is not None and (owner.text or '').rstrip('/').rsplit('/', 1)[-1] != user_id:
			# Somebody else owns it, so they see whatever we put in it.
			radius = max(radius, ImpulseRadius.INDIVIDUALS)
		# <oc:invite> holds one <oc:user> per sharee, each with the principal it
		# was shared to; an <oc:organizer> sibling is the owner, not a sharee.
		for sharee in entry.findall('.//{http://owncloud.org/ns}invite/{http://owncloud.org/ns}user/{DAV:}href'):
			radius = max(radius, principal_radius(sharee.text))
		return radius

	async def event_radius(calendar_name, attendees=None):
		"""An event reaches its attendees, plus whoever else can see the calendar."""
		attendee_radius = ImpulseRadius.INDIVIDUALS if attendees else ImpulseRadius.SELF
		return max(attendee_radius, await calendar_radius(calendar_name))

	async def event_reversibility(attendees=None):
		"""Invitations are emails sent to the attendees the moment the event is saved;
		deleting the event afterwards cannot unsend them."""
		return Reversibility.IRREVERSIBLE if attendees else Reversibility.REVERSIBLE

	async def event_size(attendees=None):
		return 1 + len(attendees or [])

	async def dav(method, path, expected, data=None, **headers):
		response = await nc_dav_request(
			nc, method, path,
			headers={'Content-Type': 'application/xml; charset=utf-8', **headers}, data=data,
		)
		if response.status_code == 412:
			raise ValueError('The event was changed in the meantime, nothing was deleted. Look it up again.')
		if response.status_code == 403:
			raise ValueError('The user is not allowed to change this calendar, nothing was deleted.')
		if response.status_code == 404 and method in ('PUT', 'DELETE'):
			# The server answers this, not 403, in a calendar somebody else shared read-only
			raise ValueError(
				'Nothing was deleted: the user is not allowed to change this calendar, or the event was deleted in the meantime.'
			)
		if response.status_code != expected:
			raise Exception(f'Calendar request {method} failed (HTTP {response.status_code})')
		return response

	async def stored_event(calendar_name, event_uid, last_modified) -> tuple[StoredEvent, set[str] | None, ImpulseRadius]:
		"""The event, the addresses of whoever owns its calendar if that is the user, and who can reach that calendar.

		Only in the version of last_modified: the confirmation can wait for long, and what is deleted then has to be
		what it showed.
		"""
		user_id = await nc.user
		response = await dav(
			'PROPFIND', f'/calendars/{quote(user_id)}/', 207, CALENDAR_PROPFIND, Depth='1',
		)
		events, owned, radius = [], True, ImpulseRadius.SELF
		found_calendar = False
		for entry in ET.fromstring(response.text).findall('{DAV:}response'):
			if entry.findtext('.//{DAV:}displayname') != calendar_name:
				continue
			found_calendar = True
			report = await dav('REPORT', _same_origin_dav_path(nc, entry.findtext('{DAV:}href')), 207, event_query(event_uid), Depth='1')
			found = parse_events(report.text, event_uid)
			if found:
				events.extend(found)
				owner = entry.findtext('.//{DAV:}owner/{DAV:}href') or ''
				owned = unquote(owner).rstrip('/').rsplit('/', 1)[-1] == user_id
				radius = entry_radius(entry, user_id)
		if not found_calendar:
			raise ValueError(f'No calendar named {calendar_name!r}; list_calendars has the names')
		if not events:
			raise ValueError(f'No event with the uid {event_uid!r} in the calendar {calendar_name!r}; look it up with search_calendar_events')
		if len(events) > 1:
			raise ValueError(f'Several calendars named {calendar_name!r} have this event; it has to be deleted in the Calendar app')
		require_unchanged(events[0], last_modified)
		if not owned:
			return events[0], None, radius
		principal = await dav(
			'PROPFIND', f'/principals/users/{quote(user_id)}/', 207, ADDRESSES_PROPFIND, Depth='0',
		)
		return events[0], parse_addresses(principal.text), radius

	async def keeps_deleted_events() -> bool:
		"""Whether deleted events go to the calendar trash bin, which the admin can turn off by keeping them 0 seconds."""
		response = await nc_dav_request(
			nc, 'PROPFIND', f'/calendars/{quote(await nc.user)}/trashbin/',
			headers={'Content-Type': 'application/xml; charset=utf-8', 'Depth': '0'}, data=TRASH_BIN_PROPFIND,
		)
		return response.status_code == 207 and trash_bin_seconds(response.text) > 0

	async def delete_event_radius(calendar_name, event_uid, last_modified):
		"""Whoever can see the calendar loses the event, and whoever is told about it gets an email."""
		event, addresses, radius = await stored_event(calendar_name, event_uid, last_modified)
		return ImpulseRadius.EXTERNAL if people_told(event, addresses) else radius

	async def delete_event_reversibility(calendar_name, event_uid, last_modified, occurrence_start=None):
		"""The calendar trash bin keeps a deleted event, but not an occurrence taken out of a series.
		Cancellations and declines cannot be unsent."""
		event, addresses, _ = await stored_event(calendar_name, event_uid, last_modified)
		if occurrence_start or people_told(event, addresses) or not await keeps_deleted_events():
			return Reversibility.IRREVERSIBLE
		return Reversibility.RECOVERABLE

	async def delete_event_size(calendar_name, event_uid, last_modified):
		event, addresses, _ = await stored_event(calendar_name, event_uid, last_modified)
		return 1 + len(people_told(event, addresses))

	async def delete_event_label(calendar_name, event_uid, last_modified, occurrence_start=None, whole_series=False):
		event, addresses, _ = await stored_event(calendar_name, event_uid, last_modified)
		what = find_occurrence(event, occurrence_start) if occurrence_start else event.main
		start = what['DTSTART'].dt
		# Two events on one day can have the same title
		clock = ''
		if isinstance(start, datetime):
			timezone_name = _timezone_name(what, start) if start.tzinfo else None
			clock = f', {_clock(start)}' + (f' ({timezone_name})' if timezone_name else '')
		# Ahead of the title, as a long one is cut
		extent = ''
		if event.recurring:
			# Without a choice the call is refused, so the card must not say that the series goes
			extent = ', only this occurrence' if occurrence_start else ', the whole series' if whole_series else ', recurring event'
		return {
			'event': f"{weekday_date(start)}{clock}{extent}: {what.get('SUMMARY', '')}",
			'recipients': people_told(event, addresses),
		}

	def list_calendars_sync():
		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		return ", ".join([cal.name for cal in calendars])

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_calendars():
		"""
		List all existing calendars by name
		:return: a comma-separated list of calendar names
		"""
		return await asyncio.to_thread(list_calendars_sync)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_pending_invitations():
		"""
		List the event invitations the user has not answered yet: neither accepted, declined nor tentatively
		accepted. Covers events in the user's own calendars that are still going on or start within the next
		370 days; earlier ones and events the user organizes are not listed.
		:return: the total and the invitations, soonest first, at most 100: summary, start, end, location, calendar and
			organizer (null if unknown). For a recurring event, invited_to says what is unanswered: the whole
			series or an occurrence and all following ones, each listed once with the next occurrence, or only
			that occurrence. With all_day, end is the day after the last day. With a warning in the result, some events could not be checked: do not
			conclude that there are no other invitations.
		"""
		return await _pending_invitations(nc, datetime.now(timezone.utc))

	def schedule_event_sync(calendar_name: str, title: str, description: str, start_date: str, end_date: str, attendees: Optional[list[str]] = None, start_time: Optional[str] = None, end_time: Optional[str] = None, location: Optional[str] = None, timezone: Optional[str] = None, recurrence_rule: Optional[str] = None):
		# Parse date and times
		start_date = datetime.strptime(start_date, "%Y-%m-%d")
		end_date = datetime.strptime(end_date, "%Y-%m-%d")

		# Set timezone (defaults to the user's profile timezone); validated even for
		# all-day events so a bad value errors instead of being silently ignored
		timezone = timezone or user_timezone(ncSync)
		tz = pytz.timezone(get_timezone(timezone))

		# Without this, the one time given would be dropped and the event would take the whole day
		if bool(start_time) != bool(end_time):
			given, missing = ('start_time', 'end_time') if start_time else ('end_time', 'start_time')
			raise ValueError(
				f"{given} was passed without {missing}. Pass both for an event with times, or neither for an all-day event."
			)

		# Combine date and time
		if start_time and end_time:
			start_time = datetime.strptime(start_time, "%I:%M %p").time()
			end_time = datetime.strptime(end_time, "%I:%M %p").time()

			start_datetime = datetime.combine(start_date, start_time)
			end_datetime = datetime.combine(end_date, end_time)
			# Compared as local times: 2 AM and 3 AM are the same moment when the clocks go forward
			if end_datetime <= start_datetime:
				raise ValueError(
					f"The event would start on {weekday_date(start_datetime)} at {_clock(start_datetime)} and end on"
					f" {weekday_date(end_datetime)} at {_clock(end_datetime)}, but it has to end after it starts."
					" For an event that ends at or after midnight, end_date is the next day."
				)
			# icalendar keeps the timezone as a TZID on datetime values
			start_datetime = tz.localize(start_datetime)
			end_datetime = tz.localize(end_datetime)
			when = _when(start_datetime, end_datetime, tz)
		else:
			if end_date < start_date:
				raise ValueError(
					f"end_date, {weekday_date(end_date)}, is before start_date, {weekday_date(start_date)}."
					" It is the last day of the event: for a single-day event, pass the same date for both."
				)
			# All-day events are DATE values; DTEND is exclusive, so the day after
			start_datetime = start_date.date()
			end_datetime = (end_date + timedelta(days=1)).date()
			when = _when(start_date.date(), end_date.date(), tz)

		# Checked before anything is created, so a rule that does not fit leaves no one-off event behind
		recurrence = event_recurrence(recurrence_rule, start_datetime, tz) if (recurrence_rule or '').strip() else None

		description_with_ai_note = f"{description}\n\n---\n\nThis event was scheduled by Nextcloud AI Assistant."

		# Create event (icalendar keeps the event's timezone as a TZID; the ics library would serialize it to UTC)
		e = ICalendarEvent()
		e.add('summary', title)
		e.add('dtstart', start_datetime)
		e.add('dtend', end_datetime)
		if recurrence is not None:
			e.add('rrule', recurrence)
		e.add('description', description_with_ai_note)
		if location:
			e.add('location', location)
		e.add('uid', str(uuid.uuid4()) + '@context-agent')
		e.add('dtstamp', datetime.now(pytz.UTC))
		for attendee in attendees or []:
			a = vCalAddress('mailto:' + attendee)
			a.params['CN'] = vText(attendee)
			a.params['PARTSTAT'] = vText('NEEDS-ACTION')
			a.params['ROLE'] = vText('REQ-PARTICIPANT')
			a.params['CUTYPE'] = vText('INDIVIDUAL')
			e.add('attendee', a)

		# let's check who we are...
		i = 0
		while i < 20:
			try:
				json = ncSync.ocs('GET', '/ocs/v2.php/cloud/user')
				break
			except (
					ConnectionError,
					Timeout
			):
				# no "as e": that would unbind the event e when the except block ends
				i += 1
				time.sleep(1)
				continue

		if i >= 20:
			raise Exception('Error fetching current user information')

		# ...and set the organizer
		organizer = vCalAddress('mailto:' + (json['email'] or ''))
		organizer.params['CN'] = vText(json['displayname'])
		e.add('organizer', organizer)

		# Add event to calendar

		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		calendar = {cal.name: cal for cal in calendars}[calendar_name]
		calendar.add_event(e.to_ical().decode())

		created = f'Created the event "{title}" in the calendar "{calendar_name}" {when}'
		if recurrence is not None:
			created += f", repeating {recurrence.to_ical().decode()}"
		if attendees:
			created += f", with the attendees {', '.join(attendees)}"
		return created + "."

	@tool
	@impulse(event_radius)
	@reversibility(event_reversibility)
	@item_count(event_size)
	@confirmation_display(highlight=('title', 'start_date', 'start_time', 'recurrence_rule', 'attendees'))
	async def schedule_event(calendar_name: str, title: str, description: str, start_date: str, end_date: str, attendees: Optional[list[str]] = None, start_time: Optional[str] = None, end_time: Optional[str] = None, location: Optional[str] = None, timezone: Optional[str] = None, recurrence_rule: Optional[str] = None):
		"""
		Create a new event or meeting in a calendar. Omit both start_time and end_time to create an all-day event, otherwise pass both.
		:param calendar_name: The name of the calendar to add the event to
		:param title: The title of the event
		:param description: The description of the event
		:param start_date: the start date of the event in the following form: YYYY-MM-DD e.g. '2024-12-01'
		:param end_date: the last day of the event, inclusive: for a single-day event pass the
			same date as start_date, for a two-day event starting '2024-12-01' pass '2024-12-02'
			and not the exclusive '2024-12-03'. For an event that ends at or after midnight,
			pass the next day. Form: YYYY-MM-DD e.g. '2024-12-01'
		:param attendees: the list of attendees to add to the event (as email addresses)
		:param start_time: the start time in the following form: HH:MM AM/PM e.g. '3:00 PM'
		:param end_time: the end time in the following form: HH:MM AM/PM e.g. '4:00 PM'
		:param location: The location of the event
		:param timezone: Timezone (e.g., 'America/New_York'). Defaults to the user's profile timezone. Must be a valid IANA timezone name.
		:param recurrence_rule: For a repeating event, an RRULE as defined by RFC 5545 with FREQ set to
			DAILY, WEEKLY, MONTHLY or YEARLY, e.g. 'FREQ=WEEKLY;BYDAY=TH' for every Thursday,
			'FREQ=WEEKLY;INTERVAL=2;BYDAY=TH;COUNT=6' for six meetings every other Thursday, or
			'FREQ=MONTHLY;BYDAY=1MO;UNTIL=20270630' for the first Monday of each month until the end of June 2027.
			start_date is the first occurrence, so it has to be a day the rule falls on.
			Omit for an event that does not repeat.
		:return: what was created, naming the weekday of each date; tell the user the weekday and the date
		"""
		return await asyncio.to_thread(
			schedule_event_sync, calendar_name, title, description, start_date, end_date, attendees,
			start_time, end_time, location, timezone, recurrence_rule,
		)

	@tool
	@impulse(delete_event_radius)
	@destructive
	@reversibility(delete_event_reversibility)
	@item_count(delete_event_size)
	@confirmation_display(labels=delete_event_label)
	async def delete_event(calendar_name: str, event_uid: str, last_modified: str, occurrence_start: Optional[str] = None, whole_series: bool = False):
		"""
		Delete or cancel an event, or one occurrence of a recurring event. If the user organizes the event, everybody
		invited is sent a cancellation; if the user was invited, the organizer is sent a decline. For a recurring
		event pass either occurrence_start or whole_series; ask the user which one if they did not say.
		:param calendar_name: The name of the calendar containing the event (obtainable via search_calendar_events)
		:param event_uid: The uid of the event (obtainable via search_calendar_events)
		:param last_modified: The last_modified of the event, exactly as returned by search_calendar_events. An event
			changed since then is not deleted
		:param occurrence_start: To delete only one occurrence of a recurring event: its start exactly as returned by
			search_calendar_events, e.g. '2027-01-11T09:00:00+01:00'
		:param whole_series: Set to true to delete a recurring event with all its past and future occurrences
		:return: what was deleted, naming the weekday of the date, and who is sent a message; tell the user both
		"""
		if occurrence_start and whole_series:
			raise ValueError('Pass either occurrence_start or whole_series, not both')
		event, addresses, _ = await stored_event(calendar_name, event_uid, last_modified)
		recurring = event.recurring
		if recurring and not occurrence_start and not whole_series:
			raise ValueError(
				'This is a recurring event: pass occurrence_start to delete one occurrence, or whole_series to delete'
				' all of them. Ask the user which one they mean if they did not say. Nothing was deleted.'
			)
		if is_single_date_invitation(event, addresses):
			raise ValueError(
				'The user was invited to only one date of a recurring event, and Nextcloud cannot delete such an'
				' invitation. Nothing was deleted.'
			)
		told = people_told(event, addresses)
		title = event.main.get('SUMMARY', '')
		deleted = event.main
		remaining = None
		if occurrence_start:
			deleted = find_occurrence(event, occurrence_start)
			title = deleted.get('SUMMARY', title)
			if recurring:
				remaining = without_occurrence(event, deleted, addresses is None or is_organizer(event, addresses) or not told)
		restorable = remaining is None and await keeps_deleted_events()
		path = _same_origin_dav_path(nc, event.href)
		# Only the version looked at here, not one changed since
		if remaining is not None:
			await dav('PUT', path, 204, remaining, **{'Content-Type': 'text/calendar; charset=utf-8', 'If-Match': event.etag})
		else:
			await dav('DELETE', path, 204, **{'If-Match': event.etag})

		return deletion_summary(
			title, weekday_date(deleted['DTSTART'].dt), whole_series=recurring and whole_series,
			occurrence=remaining is not None, restorable=restorable, told=told,
			organizer=is_organizer(event, addresses) if addresses is not None else None,
		)

	def find_free_time_slot_in_calendar_sync(participants: list[str], slot_duration: Optional[float] = None,
												  start_time: Optional[str] = None, end_time: Optional[str] = None, timezone: Optional[str] = None):
			me = ncSync.ocs('GET', '/ocs/v2.php/cloud/user')
			if not me.get('email'):
				raise Exception('Cannot look up free time slots: the current user has no email address set in their Nextcloud profile')
			if not EMAIL_ADDRESS.fullmatch(me['email']):
				raise Exception('Cannot look up free time slots: the email address in the current user\'s Nextcloud profile is not a plain email address')

			# the addresses go verbatim into the iCalendar body, so anything that could break out of the property is rejected
			for attendee in participants:
				if not EMAIL_ADDRESS.fullmatch(attendee):
					raise ValueError(f"Invalid participant '{attendee}': participants must be plain email addresses")
			if slot_duration is None:
				slot_duration = 1
			if slot_duration <= 0:
				raise ValueError("slot_duration must be a positive number of hours")

			attendees = 'ORGANIZER:mailto:' + me['email'] + '\n'
			attendees += 'ATTENDEE:mailto:' + me['email'] + '\n'
			for attendee in participants:
				attendees += f"ATTENDEE:mailto:{attendee}\n"

			# dates are interpreted in the user's timezone
			tz = pytz.timezone(get_timezone(timezone or me.get('timezone')))
			start_time, end_time = freebusy_range(start_time, end_time, tz)

			dtstart = start_time.astimezone(pytz.UTC).strftime("%Y%m%dT%H%M%SZ")
			dtend = end_time.astimezone(pytz.UTC).strftime("%Y%m%dT%H%M%SZ")

			freebusyRequest = """
BEGIN:VCALENDAR
PRODID:-//IDN nextcloud.com//Calendar app 5.1.0-beta.2//EN
CALSCALE:GREGORIAN
VERSION:2.0
METHOD:REQUEST
BEGIN:VFREEBUSY
DTSTAMP:20250131T123029Z
UID:03c8f220-d313-4c86-ae06-19fbae157079
DTSTART:{DTSTART}
DTEND:{DTEND}
{ATTENDEES}END:VFREEBUSY
END:VCALENDAR
""".replace('{ATTENDEES}', attendees).replace('{DTSTART}', dtstart).replace('{DTEND}', dtend)
			username = ncSync._session.user
			response = ncSync._session.adapter_dav.request('POST',
																	   f"{nc.app_cfg.endpoint}/remote.php/dav/calendars/{username}/outbox/",
																	   headers={
																		   "Content-Type": "text/calendar; charset=utf-8",
																		   "Depth": "0",
																	   }, data=freebusyRequest)
			if response.status_code != 200:
				raise Exception(f"Free/busy lookup failed (HTTP {response.status_code})")

			# Parse the XML schedule-response, which has one response per recipient
			namespace = {"CAL": "urn:ietf:params:xml:ns:caldav", "D": "DAV:"}
			root = ET.fromstring(response.text)
			busy_times = []
			# the server answers 200 even when it cannot resolve a recipient (e.g. someone outside this Nextcloud),
			# so a failed recipient must not be mistaken for one without busy times
			unknown_availability = []
			for recipient_response in root.findall(".//CAL:response", namespace):
				recipient = (recipient_response.findtext("CAL:recipient/D:href", "", namespace) or "").strip()
				if recipient.lower().startswith("mailto:"):
					recipient = recipient[len("mailto:"):]
				status = (recipient_response.findtext("CAL:request-status", "", namespace) or "").strip()
				vcal_element = recipient_response.find("CAL:calendar-data", namespace)
				if not status.startswith("2.") or vcal_element is None or not (vcal_element.text or "").strip():
					unknown_availability.append(f"{recipient} ({status or 'no free/busy data'})")
					continue
				vcal_text = vcal_element.text.strip()
				vcal = vobject.readOne(vcal_text)
				# one FREEBUSY property can list several comma-separated periods
				for fb in vcal.vfreebusy.contents.get("freebusy", []):
					for busy_start, busy_end in fb.value:
						if isinstance(busy_end, timedelta):
							busy_end = busy_start + busy_end
						busy_times.append((busy_start, busy_end))
			available_slots = find_available_slots(start_time, end_time, busy_times, timedelta(hours=slot_duration))
			return {
				# the slots are in the user's timezone, so they are not presented as UTC times
				"slots": [(start.astimezone(tz).isoformat(), end.astimezone(tz).isoformat()) for start, end in available_slots],
				"availability_unknown_for": unknown_availability,
			}

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def find_free_time_slot_in_calendar(participants: list[str], slot_duration: Optional[float] = None, start_time: Optional[str] = None, end_time: Optional[str] = None, timezone: Optional[str] = None):
		"""
		Finds a free time slot where all participants have time
		:param participants: The list of participants to find a free slot for (These should be email addresses. If possible use the email addresses from contacts)
		:param slot_duration: How long the time slot should be in hours, defaults to one hour
		:param start_time: the start time of the range within which to check for free slots (by default this will be now; use the following format: 2025-01-31)
		:param end_time: the end time of the range within which to check for free slots (inclusive; by default this will be 7 days after start_time; use the following format: 2025-01-31)
		:param timezone: Timezone in which start_time and end_time are interpreted and the slots are returned (e.g., 'America/New_York'). Defaults to the user's profile timezone. Must be a valid IANA timezone name.
		:return: "slots": a list of (start, end) ISO 8601 timestamps in the given timezone; "availability_unknown_for": participants whose calendars could not be checked (e.g. because they are not on this Nextcloud), so the slots may not suit them
		"""
		available_slots = await asyncio.to_thread(find_free_time_slot_in_calendar_sync, participants, slot_duration, start_time, end_time, timezone)
		return available_slots

	def add_task_sync(calendar_name: str, title: str, description: str, due_date: Optional[str] = None,
					   due_time: Optional[str] = None, timezone: Optional[str] = None):
		description_with_ai_note = f"{description}\n\n---\n\nThis task was scheduled by Nextcloud AI Assistant."

		# Create task
		c = Calendar()
		t = Todo()
		t.name = title
		t.description = description_with_ai_note

		# Parse date and times
		if due_date:
			due_date = datetime.strptime(due_date, "%Y-%m-%d")

			# Combine date and time
			if due_time:
				due_time = datetime.strptime(due_time, "%I:%M %p").time()

				due_datetime = datetime.combine(due_date, due_time)
			else:
				due_datetime = due_date

			# Set timezone (defaults to the user's profile timezone)
			timezone = timezone or user_timezone(ncSync)
			due_datetime = pytz.timezone(get_timezone(timezone)).localize(due_datetime)

			t.due = due_datetime

		# Add event to calendar
		c.todos.add(t)

		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		calendar = {cal.name: cal for cal in calendars}[calendar_name]
		calendar.add_todo(t.serialize())

		return True

	@tool
	@impulse(calendar_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def add_task(calendar_name: str, title: str, description: str, due_date: Optional[str] = None, due_time: Optional[str] = None, timezone: Optional[str] = None):
		"""
		Crete a new task in a calendar.
		:param calendar_name: The name of the calendar to add the task to
		:param title: The title of the task
		:param description: The description of the task
		:param due_date: the due date of the event in the following form: YYYY-MM-DD e.g. '2024-12-01'
		:param due_time: the due time in the following form: HH:MM AM/PM e.g. '3:00 PM'
		:param timezone: Timezone (e.g., 'America/New_York'). Defaults to the user's profile timezone. Must be a valid IANA timezone name.
		:return: bool
		"""
		await asyncio.to_thread(add_task_sync, calendar_name, title, description, due_date, due_time, timezone)

		return True

	def list_tasks_sync(calendar_name: Optional[str] = None, include_completed: bool = False):
		principal = ncSync.cal.principal()
		calendars = principal.calendars()

		tasks = []
		if calendar_name:
			calendar = {cal.name: cal for cal in calendars}[calendar_name]
			calendars_to_check = [calendar]
		else:
			calendars_to_check = calendars

		for cal in calendars_to_check:
			todos = cal.get_todos(include_completed=include_completed)
			for todo in todos:
				try:
					parsed_cal = ICalCalendar.from_ical(todo.data)
				except Exception:
					continue

				# A recurring series is several VTODOs sharing one UID: the master
				# (with the RRULE) plus one exception per moved occurrence. ics keeps
				# the last component per UID, so an exception would shadow the master
				# and the series would list with the exception's status and deadline.
				by_uid = {}
				for component in parsed_cal.walk('VTODO'):
					uid = str(component.get('uid', ''))
					group = by_uid.setdefault(uid, {'master': None, 'first': None})
					if group['first'] is None:
						group['first'] = component
					if component.get('recurrence-id') is None:
						group['master'] = component

				for uid, group in by_uid.items():
					# Without a master (a resource holding only exceptions) the first
					# component still represents the series better than nothing
					component = group['master'] or group['first']
					# .end is the explicit DUE or DTSTART + DURATION computed — a
					# duration-based task has a deadline like any other. Read it only
					# when one of them is present: otherwise .end falls back to DTSTART
					# and the task would list with a deadline it does not have.
					# Malformed temporal data reads as no deadline rather than hiding the task
					try:
						end = component.end if component.get('due') is not None or component.get('duration') is not None else None
					except Exception:
						end = None
					task_data = {
						'calendar': cal.name,
						'summary': str(component.get('summary', '')),
						'uid': uid,
						# status values are case-insensitive per RFC 5545 but the
						# filter compares uppercase, so normalize on read
						'status': str(component.get('status', 'NEEDS-ACTION')).upper(),
						'due': end.isoformat() if end else None,
						'priority': component.get('priority'),
						'description': str(component.get('description', '')),
					}
					tasks.append(task_data)

		return tasks

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_tasks(calendar_name: Optional[str] = None, filter_status: Optional[str] = None):
		"""
		List tasks from calendars. Can filter by calendar name and status.
		:param calendar_name: Optional name of the calendar to list tasks from (obtainable via list_calendars). If not provided, lists from all calendars.
		:param filter_status: Optional filter by status - one of: 'NEEDS-ACTION', 'COMPLETED', 'IN-PROCESS', 'CANCELLED'. Completed tasks are only fetched when a filter is given.
		:return: list of tasks with their details
		"""
		tasks = await asyncio.to_thread(list_tasks_sync, calendar_name, filter_status is not None)

		if filter_status:
			tasks = [t for t in tasks if t.get('status') == filter_status]

		return tasks

	def complete_task_sync(calendar_name: str, task_uid: str):
		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		calendar = {cal.name: cal for cal in calendars}[calendar_name]

		todos = calendar.get_todos(include_completed=True)
		for todo in todos:
			try:
				found = _matching_vtodos(todo.data, task_uid)
				if found is None:
					continue
				parsed_cal, components = found
				# every component of the UID completes: the master closes the
				# series and a moved occurrence is done too. One already
				# completed keeps its original completion timestamp.
				now = datetime.now(timezone.utc)
				changed = False
				for component in components:
					if component.get('status') == 'COMPLETED':
						continue
					_set_property(component, 'status', 'COMPLETED')
					_set_property(component, 'completed', now)
					changed = True
				# completing what is already done is a no-op: identical data
				# is not written back, and the timestamps stay as they were
				if not changed:
					return True

				# Serialize and save: the data holds the full series, writing a
				# single recurrence would make the client library fetch and merge
				# instead of storing the resource as-is
				todo.data = parsed_cal.to_ical().decode()
				todo.save(only_this_recurrence=False)
				return True
			except:
				continue

		return False

	@tool
	@impulse(calendar_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def complete_task(calendar_name: str, task_uid: str):
		"""
		Mark a task as completed
		:param calendar_name: The name of the calendar containing the task (obtainable via list_calendars)
		:param task_uid: The UID of the task to complete (obtainable via list_tasks)
		:return: bool indicating success
		"""
		return await asyncio.to_thread(complete_task_sync, calendar_name, task_uid)

	def update_task_sync(calendar_name: str, task_uid: str, title: Optional[str] = None, description: Optional[str] = None, due_date: Optional[str] = None, due_time: Optional[str] = None, priority: Optional[int] = None, timezone: Optional[str] = None):
		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		calendar = {cal.name: cal for cal in calendars}[calendar_name]

		# resolve the timezone before the loop, so an invalid or missing one is reported instead of swallowed below
		tz = pytz.timezone(get_timezone(timezone or user_timezone(ncSync))) if due_date else None

		todos = calendar.get_todos(include_completed=True)
		for todo in todos:
			try:
				found = _matching_vtodos(todo.data, task_uid)
				if found is None:
					continue
				parsed_cal, components = found
				# the update applies to every component of the UID: shared
				# fields stay consistent across the series, and exception
				# VTODOs keep their RECURRENCE-ID anchoring
				# The master carries the series schedule: it takes the new
				# absolute deadline. Exceptions record deliberately moved
				# occurrences, so they shift along when their target occurrence
				# still exists in the moved series instead of inheriting the
				# master's exact date.
				master = next((c for c in components if c.get('recurrence-id') is None), None)
				due_delta = None
				# a series anchored on DUE rather than DTSTART regenerates its
				# occurrences from the master's deadline: moving the deadline moves
				# the positions exceptions can attach to
				rrule_str = None
				if master is not None and 'dtstart' not in master and 'rrule' in master:
					try:
						rrule_str = master['rrule'].to_ical().decode()
					except (AttributeError, UnicodeDecodeError):
						rrule_str = None

				if due_date:
					parsed_date = datetime.strptime(due_date, "%Y-%m-%d")
					if due_time:
						parsed_time = datetime.strptime(due_time, "%I:%M %p").time()
						# a time makes the deadline a timed one, in the user's zone
						new_due = tz.localize(datetime.combine(parsed_date, parsed_time))
					else:
						bare_date = parsed_date.date()
						# a bare date is a day-level deadline, written VALUE=DATE
						# when nothing in the series carries a time. A series with
						# any timed value stays timed — stripping times off moved
						# occurrences would lose their information — and the
						# deadline then lands at local midnight
						series_timed = any(
							isinstance(member.decoded(prop), datetime)
							for member in components
							for prop in ('due', 'dtstart', 'recurrence-id')
							if prop in member
						)
						new_due = (
							tz.localize(datetime.combine(bare_date, datetime.min.time()))
							if series_timed else bare_date
						)

					if due_delta is None and master is not None and 'due' in master:
						# wall-clock delta in the series timezone: subtracting the
						# aware values would measure absolute time and steal or add
						# an hour across a daylight-saving transition. Immutable once
						# computed: stamping the master must not move the reference
						due_delta = _local_naive(new_due, tz) - _local_naive(master.decoded('due'), tz)

				for component in components:
					# Update fields if provided
					if title:
						_set_property(component, 'summary', title)
					if description:
						_set_property(component, 'description', description)
					if priority is not None:
						_set_property(component, 'priority', priority)
					if due_date:
						is_exception = component.get('recurrence-id') is not None
						if is_exception and due_delta is not None and 'due' in component:
							if master is not None and 'dtstart' not in master:
								# occurrences of a DUE-anchored series move with the master,
								# so the recurrence id must follow onto a position the rule
								# still generates: shift when the shifted id matches one, keep
								# the original when it does, and keep it too when neither
								# matches — the occurrence left the series either way and the
								# original id loses less information. The membership test
								# runs in naive wall-clock time, so a daylight-saving
								# transition cannot shift a position off its occurrence
								rid = component.decoded('recurrence-id')
								positions = []
								rid_n = _local_naive(rid, tz)
								if rrule_str is not None:
									shifted_n = rid_n + due_delta
									margin = abs(due_delta) + timedelta(days=1)
									positions = _series_positions(
										rrule_str, _local_naive(new_due, tz),
										rid_n - margin, rid_n + margin, tz,
									)
								if any(p == shifted_n for p in positions):
									_rewrite_temporal(component, 'due', _wall_shift(component.decoded('due'), due_delta, tz))
									_rewrite_temporal(component, 'recurrence-id', _wall_shift(component.decoded('recurrence-id'), due_delta, tz))
								elif any(p == rid_n for p in positions):
									# the occurrence did not move: keep the user's dates as they are
									pass
							else:
								# occurrences of a DTSTART-anchored series do not move with the
								# deadline: the recurrence id stays, the moved deadline follows
								_rewrite_temporal(component, 'due', _wall_shift(component.decoded('due'), due_delta, tz))
						else:
							_set_property(component, 'due', new_due)


					# RFC 5545 wants the temporal properties of a series in one
					# value type and CalDAV rejects mixed components with a 415:
					# DTSTART follows the deadline's type inside each component,
					# and exception values follow the series type
					if due_date:
						for member in components:
							for prop in ('dtstart', 'due', 'recurrence-id'):
								if prop not in member:
									continue
								aligned = _match_type(member.decoded(prop), new_due, tz)
								if aligned != member.decoded(prop):
									_rewrite_temporal(member, prop, aligned)

						# a series going timed takes its recurrence cutoff along: a
						# date-only UNTIL is invalid next to a zoned start, so it
						# becomes the UTC instant of its final day's end. EXDATE and
						# RDATE follow the same type rule: a bare date no longer
						# matches the timed occurrences, so the skipped or added
						# position would silently move — they convert to the time of
						# day the occurrences carry: the converted start's, or the
						# deadline's where the series regenerates from DUE alone
						if isinstance(new_due, datetime) and master is not None:
							if 'rrule' in master:
								recur = master['rrule']
								until = recur.get('UNTIL')
								cutoff = until[0] if isinstance(until, list) else until
								if cutoff is not None and not isinstance(cutoff, datetime):
									recur['UNTIL'] = [_recurrence_until(cutoff, True, tz)] if isinstance(until, list) else _recurrence_until(cutoff, True, tz)
							for kind in ('exdate', 'rdate'):
								if kind not in master:
									continue
								entries = master[kind]
								if not isinstance(entries, list):
									entries = [entries]
								values = [d.dt for entry in entries for d in entry.dts]
								# only plain dates convert: datetimes already match the
								# series type, and anything else — a period-valued RDATE
								# is a tuple — has no date form to reinterpret
								if any(isinstance(v, date) and not isinstance(v, datetime) for v in values):
									# the nominal wall clock, not a re-normalized one: on a date whose
									# midnight a daylight-saving jump skips, localizing reads midnight
									# as written while a round trip through the timezone lands on the
									# first valid clock time — and the exclusion would miss the
									# occurrences the series data still describes at midnight
									if 'dtstart' in master and isinstance(master.decoded('dtstart'), datetime):
										anchor_time = master.decoded('dtstart').time()
									else:
										anchor_time = new_due.time()
									converted = [
										tz.localize(datetime.combine(v, anchor_time)) if isinstance(v, date) and not isinstance(v, datetime) else v
										for v in values
									]
									del master[kind]
									master.add(kind, converted)

				# Serialize and save: the data holds the full series, writing a
				# single recurrence would make the client library fetch and merge
				# instead of storing the resource as-is
				todo.data = parsed_cal.to_ical().decode()
				todo.save(only_this_recurrence=False)
				return True
			except:
				continue

		return False

	@tool
	@impulse(calendar_radius)
	# Whatever it overwrites is not kept anywhere.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	async def update_task(calendar_name: str, task_uid: str, title: Optional[str] = None, description: Optional[str] = None, due_date: Optional[str] = None, due_time: Optional[str] = None, priority: Optional[int] = None, timezone: Optional[str] = None):
		"""
		Update an existing task
		:param calendar_name: The name of the calendar containing the task (obtainable via list_calendars)
		:param task_uid: The UID of the task to update (obtainable via list_tasks)
		:param title: New title for the task
		:param description: New description for the task
		:param due_date: New due date in the form: YYYY-MM-DD e.g. '2024-12-01'
		:param due_time: New due time in the form: HH:MM AM/PM e.g. '3:00 PM'
		:param priority: Priority from 0 (undefined) to 9 (lowest), where 1 is highest priority
		:param timezone: Timezone (e.g., 'America/New_York'). Defaults to the user's profile timezone. Must be a valid IANA timezone name.
		:return: bool indicating success
		"""
		return await asyncio.to_thread(update_task_sync, calendar_name, task_uid, title, description, due_date, due_time, priority, timezone)

	def delete_task_sync(calendar_name: str, task_uid: str):
		principal = ncSync.cal.principal()
		calendars = principal.calendars()
		calendar = {cal.name: cal for cal in calendars}[calendar_name]

		todos = calendar.get_todos(include_completed=True)
		for todo in todos:
			# Parse the todo data using ics library to find the right one
			try:
				ical_data = todo.data
				parsed_cal = Calendar(ical_data)

				for ics_todo in parsed_cal.todos:
					if ics_todo.uid == task_uid:
						# Delete the todo
						todo.delete()
						return True
			except:
				continue

		return False

	@tool
	@impulse(calendar_radius)
	@destructive
	# Deleted calendar objects go to the calendar trash bin first.
	@reversibility(Reversibility.RECOVERABLE)
	@item_count(1)
	async def delete_task(calendar_name: str, task_uid: str):
		"""
		Delete a task
		:param calendar_name: The name of the calendar containing the task (obtainable via list_calendars)
		:param task_uid: The UID of the task to delete (obtainable via list_tasks)
		:return: bool indicating success
		"""
		return await asyncio.to_thread(delete_task_sync, calendar_name, task_uid)

	return [
		list_calendars,
		list_pending_invitations,
		schedule_event,
		delete_event,
		find_free_time_slot_in_calendar,
		add_task,
		list_tasks,
		complete_task,
		update_task,
		delete_task
	]

def get_category_name():
	return "Calendar and Tasks"

async def is_available(nc: AsyncNextcloudApp):
	return True