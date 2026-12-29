# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read and change file system tags through the Nextcloud DAV endpoints.

Tags themselves live in `/remote.php/dav/systemtags/`, where a POST creates a new
tag and returns its id in the `Content-Location` header. Assignments live in
`/remote.php/dav/systemtags-relations/files/<file_id>/`, where PUT assigns a tag
by id and DELETE removes the assignment.
"""
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlsplit

from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.session import nc_dav_request

_DAV = '{DAV:}'
_OWNCLOUD = '{http://owncloud.org/ns}'

_TAG_PROPFIND = (
	'<?xml version="1.0" encoding="UTF-8"?>'
	'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
	'<d:prop>'
	'<oc:id />'
	'<oc:display-name />'
	'<oc:user-visible />'
	'<oc:user-assignable />'
	'<oc:can-assign />'
	'</d:prop>'
	'</d:propfind>'
)


def _tags_from_multistatus(text: str) -> list[dict]:
	"""Collect the tags from a PROPFIND multistatus response."""
	root = ET.fromstring(text)
	tags = []
	for response in root.findall(f'{_DAV}response'):
		for prop in response.findall(f'{_DAV}propstat/{_DAV}prop'):
			id_element = prop.find(f'{_OWNCLOUD}id')
			name_element = prop.find(f'{_OWNCLOUD}display-name')
			if id_element is None or name_element is None:
				continue
			tag_id = (id_element.text or '').strip()
			name = name_element.text or ''
			can_assign_element = prop.find(f'{_OWNCLOUD}can-assign')
			can_assign = (
				(can_assign_element.text or '').strip().lower() in ('true', '1')
				if can_assign_element is not None else False
			)
			if tag_id and name:
				tags.append({'id': tag_id, 'name': name, 'can_assign': can_assign})
				break
	return tags


def _header_value(response, name: str) -> str | None:
	headers = response.headers
	for key in (name, name.lower(), name.title()):
		value = headers.get(key)
		if value:
			return value
	return None


async def list_tags(nc: AsyncNextcloudApp) -> list[dict]:
	"""All tags the current user can see, with their ids and display names."""
	response = await nc_dav_request(
		nc,
		'PROPFIND',
		f"{nc.app_cfg.endpoint}/remote.php/dav/systemtags/",
		headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
		data=_TAG_PROPFIND,
	)
	response.raise_for_status()
	return _tags_from_multistatus(response.text)


async def create_tag(nc: AsyncNextcloudApp, name: str) -> str:
	"""Create a public tag and return its id."""
	response = await nc_dav_request(
		nc,
		'POST',
		f"{nc.app_cfg.endpoint}/remote.php/dav/systemtags/",
		headers={"Content-Type": "application/json"},
		json={'name': name, 'userVisible': True, 'userAssignable': True},
	)
	if response.status_code == 403:
		raise RuntimeError(
			f"Could not create tag {name!r}: only administrators may create tags on this Nextcloud"
		)
	if response.status_code == 409:
		raise ValueError(
			f"Could not create tag {name!r}: a tag with this name already exists"
			" (it may be hidden from you or restricted)"
		)
	response.raise_for_status()
	location = _header_value(response, 'content-location')
	if not location:
		raise RuntimeError(f"Nextcloud created tag {name!r} but did not return its location")
	path = urlsplit(location).path.rstrip('/')
	tag_id = unquote(path.rsplit('/', 1)[-1]) if path else ''
	if not tag_id:
		raise RuntimeError(f"Nextcloud created tag {name!r} but its location held no id: {location!r}")
	return tag_id


def _relations_url(nc: AsyncNextcloudApp, file_id: int, tag_id: str | None = None) -> str:
	url = (
		f"{nc.app_cfg.endpoint}/remote.php/dav/systemtags-relations/files/"
		f"{quote(str(file_id), safe='')}"
	)
	if tag_id is not None:
		url += f"/{quote(str(tag_id), safe='')}"
	return url


async def get_file_tags(nc: AsyncNextcloudApp, file_id: int) -> list[dict]:
	"""The tags currently assigned to this file or folder."""
	response = await nc_dav_request(
		nc,
		'PROPFIND',
		_relations_url(nc, file_id),
		headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
		data=_TAG_PROPFIND,
	)
	response.raise_for_status()
	return _tags_from_multistatus(response.text)


async def assign_file_tag(nc: AsyncNextcloudApp, file_id: int, tag_id: str) -> None:
	response = await nc_dav_request(nc, 'PUT', _relations_url(nc, file_id, tag_id))
	response.raise_for_status()


async def unassign_file_tag(nc: AsyncNextcloudApp, file_id: int, tag_id: str) -> None:
	response = await nc_dav_request(nc, 'DELETE', _relations_url(nc, file_id, tag_id))
	response.raise_for_status()
