# SPDX-FileCopyrightText: 2026 Dick Tump
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read-only, bounded calendar event search tools."""

from __future__ import annotations

import asyncio
from urllib.parse import SplitResult, urlsplit

from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.calendar_search import (
    MAX_CALENDARS,
    CalendarCollection,
    SearchBounds,
    calendar_home_propfind_body,
    calendar_query_body,
    current_user_principal_propfind_body,
    event_identity,
    event_sort_key,
    expand_and_filter_events_bounded,
    parse_calendar_collections,
    parse_calendar_data,
    parse_calendar_home,
    parse_current_user_principal,
    principal_calendar_home_propfind_body,
    validate_search,
)
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, impulse, read_only
from ex_app.lib.all_tools.lib.session import nc_dav_request

MAX_CONCURRENT_CALENDAR_QUERIES = 4
MAX_PROCESSED_OCCURRENCES_PER_SEARCH = 250_000
# Nextcloud exposes cached WebCal subscriptions as calendars only when this request header is present.
WEBCAL_CACHING_HEADERS = {"X-NC-CalDAV-Webcal-Caching": "On"}
DEFAULT_ORIGIN_PORTS = {"http": 80, "https": 443}


class CalendarRequestError(RuntimeError):
    def __init__(self, status_code: int, request_stage: str):
        super().__init__(f"Unexpected HTTP status {status_code}")
        self.status_code = status_code
        self.request_stage = request_stage


async def get_tools(nc: AsyncNextcloudApp):
    @tool
    @impulse(ImpulseRadius.SELF)
    @read_only
    async def search_calendar_events(
        range_start: str,
        range_end: str,
        calendar_names: list[str] | None = None,
        text_term_groups: list[list[str]] | None = None,
        limit: int = 50,
        modified_since: str | None = None,
    ):
        """Search the current user's calendar events in a required, bounded time range.

        Use ISO 8601 date-times with a UTC offset or Z. range_end is exclusive.
        Recurrences are expanded, moved exceptions replace their original occurrence, and cancellations are omitted.
        Use text_term_groups to search summary, description, location and categories before events are returned.
        Terms within one group are alternatives (OR), while every group must match (AND).
        Supply likely synonyms or translations as alternatives when the user's wording and calendar language may differ.
        An empty complete result proves no matching events. Never infer absence when complete is false.
        If a result is incomplete, narrow the date range, calendars or search terms before retrying.
        Use modified_since to find events in the range that were created or changed after a point in time.
        Deleted events and events moved out of the range are not listed, so modified_since only covers events whose
        current time is in the range and cannot show that an event was removed or moved away.
        :param range_start: Inclusive range start, for example 2026-10-01T00:00:00+02:00.
        :param range_end: Exclusive range end, no more than 370 days after range_start.
        :param calendar_names: Optional exact calendar display names. Searches every event calendar when omitted.
        :param text_term_groups: Optional groups of case-insensitive substring alternatives.
        :param limit: Maximum events returned, from 1 to 100.
        :param modified_since: Optional date-time with a UTC offset or Z; only events the server stored as
            created or changed after it, to the second: an event changed in the same second is listed too.
            A change to one occurrence of a recurring event counts for the whole series.
        :return: Matching event fields, with the uid that identifies an event, or a whole series, to other tools and last_modified when the server stored the event, plus explicit
            completeness, truncation and failure metadata.
        """
        try:
            bounds, requested_names, term_groups, result_limit = validate_search(
                range_start,
                range_end,
                calendar_names,
                text_term_groups,
                limit,
                modified_since,
            )
        except ValueError as exception:
            # Model-generated tool arguments are reported as a structured result, not a tool exception.
            return _input_validation_result(exception)
        return await _search_calendar_events(
            nc,
            bounds=bounds,
            requested_names=requested_names,
            term_groups=term_groups,
            result_limit=result_limit,
        )

    return [search_calendar_events]


async def _search_calendar_events(
    nc: AsyncNextcloudApp,
    *,
    bounds: SearchBounds,
    requested_names: list[str] | None,
    term_groups: list[list[str]],
    result_limit: int,
) -> dict:
    """Discover, select, query and aggregate calendars while preserving partial failures."""
    failures = []
    try:
        calendars, failed_discovery_responses = await _list_event_calendars(nc)
    except Exception as exception:
        return _failed_result(bounds, _failure_entry("calendar_discovery", exception))
    if failed_discovery_responses:
        failures.append(
            {
                "stage": "calendar_discovery",
                "error": "Some calendar collections could not be inspected",
                "count": failed_discovery_responses,
            }
        )

    selected_calendars, missing_names = _select_calendars(calendars, requested_names)
    if missing_names:
        failures.append(
            {
                "stage": "calendar_selection",
                "error": "Requested calendars were not found",
                "calendars": missing_names,
            }
        )

    selected_calendars, calendar_limit_failure = _apply_calendar_limit(selected_calendars)
    if calendar_limit_failure:
        failures.append(calendar_limit_failure)

    events, matches_found, search_failures, resource_truncated = await _search_selected_calendars(
        nc,
        selected_calendars,
        bounds,
        term_groups,
        result_limit,
    )
    failures.extend(search_failures)
    resource_truncated = resource_truncated or calendar_limit_failure is not None

    unique_events = {event_identity(event): event for event in events}
    sorted_events = sorted(
        unique_events.values(),
        key=lambda event: event_sort_key(event, bounds.start.tzinfo),
    )
    for event in sorted_events:
        event["uid"] = event.pop("_uid", "")
        event.pop("_calendar_href", None)
    result_truncated = matches_found > result_limit
    # Discovery, selection, query or processing limits make absence unreliable.
    truncated = resource_truncated or result_truncated
    complete = not failures and not truncated
    result = {
        "range": {
            "start": bounds.start.isoformat(),
            "end": bounds.end.isoformat(),
            "end_exclusive": True,
        },
        **({"modified_since": bounds.modified_after.isoformat()} if bounds.modified_after else {}),
        "complete": complete,
        "truncated": truncated,
        "calendars_searched": [calendar.name for calendar in selected_calendars],
        "matches_found": matches_found,
        "returned": min(len(sorted_events), result_limit),
        "events": sorted_events[:result_limit],
        "failures": failures,
    }
    if not complete:
        result["completeness_warning"] = "The search was incomplete. Do not infer that an event is absent."
    return result


def _apply_calendar_limit(
    calendars: list[CalendarCollection],
) -> tuple[list[CalendarCollection], dict | None]:
    if len(calendars) <= MAX_CALENDARS:
        return calendars, None
    return calendars[:MAX_CALENDARS], {
        "stage": "calendar_limit",
        "error": "Calendar processing limit reached",
        "limit": MAX_CALENDARS,
    }


async def _search_selected_calendars(
    nc: AsyncNextcloudApp,
    calendars: list[CalendarCollection],
    bounds: SearchBounds,
    term_groups: list[list[str]],
    result_limit: int,
) -> tuple[list[dict], int, list[dict], bool]:
    events = []
    matches_found = 0
    failures = []
    resource_truncated = False
    # Bound the full request and processing lifetime to cap concurrent DAV work and parsed response data.
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_CALENDAR_QUERIES)
    query_body = calendar_query_body(bounds)
    occurrence_limit = MAX_PROCESSED_OCCURRENCES_PER_SEARCH // max(1, len(calendars))
    calendar_results = await asyncio.gather(
        *(
            _search_calendar(
                nc,
                calendar,
                bounds,
                term_groups,
                query_body,
                semaphore,
                result_limit,
                occurrence_limit,
            )
            for calendar in calendars
        )
    )
    for calendar_events, calendar_matches, calendar_failures, calendar_truncated in calendar_results:
        events.extend(calendar_events)
        matches_found += calendar_matches
        failures.extend(calendar_failures)
        resource_truncated = resource_truncated or calendar_truncated
    return events, matches_found, failures, resource_truncated


async def _search_calendar(
    nc: AsyncNextcloudApp,
    calendar: CalendarCollection,
    bounds: SearchBounds,
    term_groups: list[list[str]],
    query_body: str,
    semaphore: asyncio.Semaphore,
    result_limit: int,
    occurrence_limit: int,
) -> tuple[list[dict], int, list[dict], bool]:
    async with semaphore:
        try:
            xml_text = await _calendar_report(nc, calendar, query_body)
            # XML parsing and recurrence expansion are synchronous and may be expensive.
            return await asyncio.to_thread(
                _process_calendar_response,
                xml_text,
                calendar,
                bounds,
                term_groups,
                result_limit,
                occurrence_limit,
            )
        except Exception as exception:
            failure = _failure_entry("calendar_query", exception)
            failure["calendar"] = calendar.name
            return [], 0, [failure], False


def _process_calendar_response(
    xml_text: str,
    calendar: CalendarCollection,
    bounds: SearchBounds,
    term_groups: list[list[str]],
    result_limit: int,
    occurrence_limit: int,
) -> tuple[list[dict], int, list[dict], bool]:
    """Process one calendar response without letting a bad resource discard its other events."""
    resources, failed_resources, resource_truncated = parse_calendar_data(xml_text, bounds.modified_after)
    failures = []
    if failed_resources:
        failures.append(
            {
                "calendar": calendar.name,
                "stage": "resource_read",
                "error": "Some calendar resources could not be read",
                "count": failed_resources,
            }
        )
    if resource_truncated:
        failures.append(
            {
                "calendar": calendar.name,
                "stage": "resource_limit",
                "error": "Calendar resource processing limit reached",
            }
        )

    retained_events: dict[tuple, dict] = {}
    matched_identities: set[tuple] = set()
    remaining_occurrences = occurrence_limit
    occurrence_truncated = False
    parse_failures = 0
    for resource in resources:
        try:
            expansion = expand_and_filter_events_bounded(
                resource.data,
                calendar.name,
                bounds,
                term_groups,
                processing_limit=remaining_occurrences,
            )
            if expansion.truncated:
                occurrence_truncated = True
                continue
            remaining_occurrences -= expansion.processing_cost
            for event in expansion.events:
                event["_calendar_href"] = calendar.href
                if resource.last_modified is not None:
                    event["last_modified"] = resource.last_modified.isoformat()
                identity = event_identity(event)
                matched_identities.add(identity)
                _retain_earliest_event(retained_events, identity, event, result_limit, bounds)
        except Exception:
            # One malformed or unsupported resource must not make the calendar's successful matches disappear.
            parse_failures += 1
    if parse_failures:
        failures.append(
            {
                "calendar": calendar.name,
                "stage": "event_parsing",
                "error": "Some calendar resources contained invalid or unsupported event data",
                "count": parse_failures,
            }
        )
    if occurrence_truncated:
        failures.append(
            {
                "calendar": calendar.name,
                "stage": "occurrence_limit",
                "error": "Calendar occurrence processing limit reached",
                "limit": occurrence_limit,
            }
        )
    events = sorted(retained_events.values(), key=lambda event: event_sort_key(event, bounds.start.tzinfo))
    return events, len(matched_identities), failures, resource_truncated or occurrence_truncated


def _retain_earliest_event(
    retained_events: dict,
    identity: tuple,
    event: dict,
    result_limit: int,
    bounds: SearchBounds,
) -> None:
    if identity in retained_events:
        retained_events[identity] = event
        return
    if len(retained_events) < result_limit:
        retained_events[identity] = event
        return
    latest_identity = max(
        retained_events,
        key=lambda retained_identity: event_sort_key(retained_events[retained_identity], bounds.start.tzinfo),
    )
    event_key = event_sort_key(event, bounds.start.tzinfo)
    latest_key = event_sort_key(retained_events[latest_identity], bounds.start.tzinfo)
    if event_key < latest_key:
        retained_events.pop(latest_identity)
        retained_events[identity] = event


def get_category_name():
    return "Calendar: Advanced Search"


async def is_available(nc: AsyncNextcloudApp):
    return True


async def _list_event_calendars(nc: AsyncNextcloudApp) -> tuple[list[CalendarCollection], int]:
    """Follow CalDAV principal discovery to the current user's event calendars."""
    _, principal_xml = await _current_user_principal(nc)
    return await _calendars_of_principal(nc, principal_xml)


async def _current_user_principal(nc: AsyncNextcloudApp) -> tuple[str, str]:
    """The href of the current user's DAV principal, and the properties it was asked for as XML."""
    principal_response = await nc_dav_request(
        nc,
        "PROPFIND",
        "/",
        headers=_dav_headers("0"),
        data=current_user_principal_propfind_body(),
    )
    _require_success(principal_response, {207}, "current_user_principal")
    principal_href = parse_current_user_principal(principal_response.text)

    home_response = await nc_dav_request(
        nc,
        "PROPFIND",
        _same_origin_dav_path(nc, principal_href),
        headers=_dav_headers("0"),
        data=principal_calendar_home_propfind_body(),
    )
    _require_success(home_response, {207}, "calendar_home")
    return principal_href, home_response.text


async def _calendars_of_principal(
    nc: AsyncNextcloudApp,
    principal_xml: str,
    *,
    subscriptions: bool = True,
) -> tuple[list[CalendarCollection], int]:
    """The event calendars in the principal's calendar home, with or without cached WebCal subscriptions."""
    home_path = _same_origin_dav_path(nc, parse_calendar_home(principal_xml))
    calendars_response = await nc_dav_request(
        nc,
        "PROPFIND",
        home_path,
        headers=_dav_headers("1", subscriptions=subscriptions),
        data=calendar_home_propfind_body(),
    )
    _require_success(calendars_response, {207}, "calendar_collections")
    return parse_calendar_collections(calendars_response.text)


async def _calendar_report(nc: AsyncNextcloudApp, calendar: CalendarCollection, body: str) -> str:
    request_path = _same_origin_dav_path(nc, calendar.href)
    response = await nc_dav_request(
        nc,
        "REPORT",
        request_path,
        headers=_dav_headers("1"),
        data=body,
    )
    _require_success(response, {207}, "calendar_query")
    return response.text


def _dav_headers(depth: str, *, subscriptions: bool = True) -> dict[str, str]:
    return {
        "Content-Type": "application/xml; charset=utf-8",
        "Depth": depth,
        **(WEBCAL_CACHING_HEADERS if subscriptions else {}),
    }


def _same_origin_dav_path(nc: AsyncNextcloudApp, href: str) -> str:
    # WebCal subscriptions are read from Nextcloud's cached DAV collection, never from their external URL.
    target = urlsplit(href)
    endpoint = urlsplit(nc._session.cfg.endpoint)
    if target.scheme or target.netloc:
        target_origin = _normalized_origin(target, fallback_scheme=endpoint.scheme)
        endpoint_origin = _normalized_origin(endpoint)
        if target_origin is None or target_origin != endpoint_origin:
            raise ValueError("Calendar collection URL does not belong to this Nextcloud server")
    dav_path = urlsplit(nc._session.cfg.dav_endpoint).path.rstrip("/")
    if target.path == dav_path:
        relative_path = "/"
    elif target.path.startswith(f"{dav_path}/"):
        relative_path = target.path[len(dav_path) :]
    else:
        raise ValueError("Calendar collection URL is outside the Nextcloud DAV endpoint")
    return relative_path + (f"?{target.query}" if target.query else "")


def _normalized_origin(url: SplitResult, fallback_scheme: str | None = None) -> tuple[str, str, int | None] | None:
    scheme = (url.scheme or fallback_scheme or "").casefold()
    hostname = url.hostname
    if not scheme or hostname is None:
        return None
    try:
        explicit_port = url.port
    except ValueError:
        return None
    return scheme, hostname.casefold(), explicit_port if explicit_port is not None else DEFAULT_ORIGIN_PORTS.get(scheme)


def _require_success(response, allowed_statuses: set[int], request_stage: str) -> None:
    if response.status_code not in allowed_statuses:
        raise CalendarRequestError(response.status_code, request_stage)


def _select_calendars(
    calendars: list[CalendarCollection],
    requested_names: list[str] | None,
) -> tuple[list[CalendarCollection], list[str]]:
    if requested_names is None:
        return calendars, []
    requested = {name.casefold(): name for name in requested_names}
    selected = [calendar for calendar in calendars if calendar.name.casefold() in requested]
    found = {calendar.name.casefold() for calendar in selected}
    missing = [name for name in requested_names if name.casefold() not in found]
    return selected, missing


def _failure_entry(stage: str, exception: Exception) -> dict:
    failure = {
        "stage": stage,
        "error": f"{stage.replace('_', ' ').capitalize()} failed ({type(exception).__name__})",
    }
    if isinstance(exception, CalendarRequestError):
        failure["http_status"] = exception.status_code
        failure["request_stage"] = exception.request_stage
    return failure


def _failed_result(bounds, failure: dict) -> dict:
    return {
        "range": {
            "start": bounds.start.isoformat(),
            "end": bounds.end.isoformat(),
            "end_exclusive": True,
        },
        "complete": False,
        "truncated": False,
        "calendars_searched": [],
        "matches_found": 0,
        "returned": 0,
        "events": [],
        "failures": [failure],
        "completeness_warning": "The search was incomplete. Do not infer that an event is absent.",
    }


def _input_validation_result(exception: ValueError) -> dict:
    return {
        "range": None,
        "complete": False,
        "truncated": False,
        "calendars_searched": [],
        "matches_found": 0,
        "returned": 0,
        "events": [],
        "failures": [
            {
                "stage": "input_validation",
                "error": str(exception),
            }
        ],
        "completeness_warning": "The search did not run because its input was invalid.",
    }
