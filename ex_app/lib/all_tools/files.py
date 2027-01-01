# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote

from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp
from nc_py_api._exceptions import NextcloudException
from nc_py_api.files.files_async import AsyncFilesAPI, FsNode

from ex_app.lib.all_tools.lib.audience import file_path_radius
from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	destructive,
	destructive_if,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.files import (
	MAX_FILE_SIZE,
	SEARCH_INSTEAD,
	chunks_of,
	count_file_tree,
	find_text_in_file as find_text_in_file_at_path,
	format_fs_node,
	format_lines,
	get_file_content_from_int_link,
	get_file_id_by_path as resolve_file_id_by_path,
	get_file_id_from_file_url,
	is_parseable,
	parse_file_text,
	read_part,
	trash_enabled,
)
from ex_app.lib.all_tools.lib.systemtags import (
	assign_file_tag,
	create_tag,
	get_file_tags as fetch_file_tags,
	list_tags as fetch_tags,
	unassign_file_tag,
)
from ex_app.lib.all_tools.lib.session import nc_dav_request


def _validate_path(path: str) -> str:
	"""Reject path traversal attempts in a user-supplied file path."""
	if not isinstance(path, str):
		raise ValueError(f'Invalid path: {path!r}')
	for segment in path.split('/'):
		if segment in ('.', '..'):
			raise ValueError(f'Invalid path (traversal not allowed): {path!r}')
	return path


def _normalize_file_paths(file_paths: str | list[str]) -> list[str]:
	"""Accept one path or a list of them and reject traversal."""
	paths = [file_paths] if isinstance(file_paths, str) else list(file_paths or [])
	if not paths:
		raise ValueError("No file paths given")
	for path in paths:
		if not isinstance(path, str) or not path:
			raise ValueError(f"Invalid file path: {path!r}")
		_validate_path(path)
	return paths


def _normalize_tag_names(tags: str | list[str]) -> list[str]:
	"""Accept one tag name or a list of them, trimming, deduplicating and rejecting empty ones."""
	names = [tags] if isinstance(tags, str) else list(tags or [])
	result = []
	seen = set()
	for name in names:
		if not isinstance(name, str):
			raise ValueError(f"Invalid tag name: {name!r}")
		name = name.strip()
		if not name:
			raise ValueError("Tag names cannot be empty")
		key = name.casefold()
		if key not in seen:
			seen.add(key)
			result.append(name)
	if not result:
		raise ValueError("No tag names given")
	return result


def _dav_file_url(nc: AsyncNextcloudApp, user_id: str, path: str) -> str:
	"""The user's DAV URL of a path, escaped: `#`, `?` and `%` stay in the name, and it is ASCII for headers."""
	return f"{nc.app_cfg.endpoint}/remote.php/dav/files/{quote(user_id, safe='')}/{quote(path.lstrip('/'))}"


async def get_tools(nc: AsyncNextcloudApp):

	async def path_radius(path):
		"""Who the file or folder at this path is already shared with, directly or through a parent."""
		return await file_path_radius(nc, path)

	async def tags_radius(file_paths=None):
		"""Tags on these files are visible to whoever can already reach them."""
		return await file_path_radius(nc, *_normalize_file_paths(file_paths))

	def tags_count(file_paths=None):
		"""How many files this call changes, each file counted once."""
		return len(set(_normalize_file_paths(file_paths)))

	async def tags_label(file_paths=None, tags=None, create_missing=False):
		files = _normalize_file_paths(file_paths)
		names = _normalize_tag_names(tags)
		if not create_missing:
			return {'file': files, 'tag': names}
		existing = {tag['name'].casefold() for tag in await fetch_tags(nc)}
		new_names = [name for name in names if name.casefold() not in existing]
		existing_names = [name for name in names if name.casefold() in existing]
		labels = {'file': files}
		if new_names:
			labels['new_public_tag'] = new_names
		if existing_names:
			labels['tag'] = existing_names
		return labels

	async def resolve_file_ids(paths):
		return [await resolve_file_id_by_path(nc, path) for path in paths]

	async def resolve_tags(tag_names, *, create_missing=False, suggest_create=False):
		tags = await fetch_tags(nc)
		by_name = {tag['name'].casefold(): tag for tag in tags}
		for name in tag_names:
			tag = by_name.get(name.casefold())
			if tag is not None and not tag.get('can_assign'):
				raise ValueError(f"Tag {tag['name']!r} is not assignable by the current user")
		missing = [name for name in tag_names if name.casefold() not in by_name]
		if missing:
			if not create_missing:
				available = sorted(tag['name'] for tag in tags if tag.get('can_assign'))
				available_text = ', '.join(repr(name) for name in available) or 'none'
				missing_text = ', '.join(repr(name) for name in missing)
				plural = 'Tags not found' if len(missing) > 1 else 'Tag not found'
				hint = ' Pass create_missing=True to create a new public tag.' if suggest_create else ''
				raise ValueError(f"{plural}: {missing_text}. Available tags: {available_text}.{hint}")
			for name in missing:
				tag_id = await create_tag(nc, name)
				by_name[name.casefold()] = {'id': tag_id, 'name': name, 'can_assign': True}
		return [by_name[name.casefold()] for name in tag_names]

	async def transfer_radius(source_path=None, destination_path=None):
		"""A copy or move reaches whoever can see either end of it."""
		return await file_path_radius(nc, source_path, destination_path)

	async def _target_taken(target):
		"""Whether a write to this path would land on something, and so replace it.

		Both PUT and COPY overwrite by default, so whether anything is lost comes
		down to the target being free. A free path is the common case and says so
		by raising 404, not by returning empty.
		"""
		if not target:
			# Without a target the call cannot succeed; let the tool report that
			# rather than asking the user about a write that will not happen.
			return False
		try:
			existing = await AsyncFilesAPI(nc._session).by_path(_validate_path(target))
		except NextcloudException as e:
			if e.status_code == 404:
				return False
			# Anything else leaves the question open, and an open question is
			# answered by asking the user.
			raise
		return existing is not None

	async def path_taken(path=None):
		"""Whether writing to this path would replace a file that is already there."""
		return await _target_taken(path)

	async def destination_taken(destination_path=None):
		"""Whether a copy would land on something, and so replace it."""
		return await _target_taken(destination_path)

	async def _write_reversibility(target):
		"""A write onto a free path is undone by deleting what it made; one onto a
		taken path only from the versions or the trash of what it replaced."""
		return Reversibility.RECOVERABLE if await _target_taken(target) else Reversibility.REVERSIBLE

	async def path_write_reversibility(path=None):
		return await _write_reversibility(path)

	async def destination_write_reversibility(destination_path=None):
		return await _write_reversibility(destination_path)

	async def deletion_reversibility():
		"""Deleted files go to the trash bin, unless it is switched off."""
		return Reversibility.RECOVERABLE if await trash_enabled(nc) else Reversibility.IRREVERSIBLE

	async def tree_count(path=None, count_limit=None):
		"""Everything at this path, folder contents included."""
		return await count_file_tree(nc, _validate_path(path), count_limit)

	async def transfer_count(source_path=None, destination_path=None, count_limit=None):
		"""What a copy or move carries over, plus whatever it lands on."""
		count = await count_file_tree(nc, _validate_path(source_path), count_limit)
		if count < count_limit and destination_path:
			count += await count_file_tree(nc, _validate_path(destination_path), count_limit - count)
		return count

	async def _file_lines(file_path: str, from_line: int | None, to_line: int | None) -> str:
		"""Lines of a file, downloaded only as far as they go."""
		from_line = 1 if from_line is None else from_line
		if from_line == 0 or (to_line is not None and (from_line < 0 or to_line < from_line)):
			return (
				f'Invalid line range {from_line} to {to_line}: lines are counted from 1, or from -1 for the last line; '
				'to_line cannot be before from_line and goes only with a from_line from 1'
			)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]
		response = await nc_dav_request(nc, 'GET', _dav_file_url(nc, user_id, file_path), headers={
			"Content-Type": "application/json",
		}, stream=True)
		try:
			response.raise_for_status()
			parseable = is_parseable(response.headers.get('Content-Type', ''))
			if not parseable:
				chunks = await response.iter_content(chunk_size=65536)
				part, from_line, last_line, more = await read_part(chunks, from_line, to_line)
				if b'\0' in part:
					raise RuntimeError('its content is not text')
				text = part.decode(response.encoding or 'utf-8', errors='replace')
		except RuntimeError as e:
			return f'Failed to read the file: {e}'
		finally:
			await response.close()

		if parseable:
			try:
				text = await parse_file_text(nc, file_path=file_path)
				part, from_line, last_line, more = await read_part(chunks_of(text.encode('utf-8')), from_line, to_line)
			except RuntimeError as e:
				return f'Failed to read the file: {e}'
			text = part.decode('utf-8', errors='replace')
		return format_lines(file_path, from_line, text, last_line, more)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_content(file_path: str, from_line: int | None = None, to_line: int | None = None):
		"""
		Get the content of a nextcloud-internal file of the current user.
		For PDF and office documents (docx, doc, odt, rtf) it returns the text in them.
		For a file too large to read whole, read a part by line numbers, e.g. around those find_text_in_file gives.
		:param file_path: the path of the file
		:param from_line: the first line to read, counted from 1; -3 for the last 3 lines. Default = the whole file
		:param to_line: the last line to read, included. Default = up to the end
		:return: the content of the file; for a part, its lines and whether the file goes on
		"""

		_validate_path(file_path)
		if from_line is not None or to_line is not None:
			return await _file_lines(file_path, from_line, to_line)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		# Streamed, so the body is only read for a text file within the limit
		response = await nc_dav_request(nc, 'GET', _dav_file_url(nc, user_id, file_path), headers={
			"Content-Type": "application/json",
		}, stream=True)
		try:
			response.raise_for_status()
			parseable = is_parseable(response.headers.get('Content-Type', ''))
			if not parseable:
				length = response.headers.get('Content-Length', '')
				if length.isdigit() and int(length) > MAX_FILE_SIZE:
					return (
						f'Failed to read the file: it is too large to download at {length} bytes, '
						f'the limit is {MAX_FILE_SIZE} bytes. {SEARCH_INSTEAD}'
					)
				# Without a Content-Length the size is only known while reading
				content = b''
				async for chunk in await response.iter_content(chunk_size=8192):
					content += chunk
					if len(content) > MAX_FILE_SIZE:
						return (
							f'Failed to read the file: it is too large to download, '
							f'the limit is {MAX_FILE_SIZE} bytes. {SEARCH_INSTEAD}'
						)
				# Nextcloud sends text files with charset=UTF-8, other files have none
				text = content.decode(response.encoding or 'utf-8', errors='replace')
		finally:
			await response.close()

		if parseable:
			try:
				text = await parse_file_text(nc, file_path=file_path)
			except RuntimeError as e:
				return f'Failed to read the file: {e}'
		size = len(text.encode('utf-8'))
		if size > MAX_FILE_SIZE:
			return (
				f'Failed to read the file: its text is too large to return at {size} bytes, '
				f'the limit is {MAX_FILE_SIZE} bytes. {SEARCH_INSTEAD}'
			)
		return text

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_content_by_file_link(file_url: str):
		"""
		Get the content of a Nextcloud file with the internal link to that file.
		This is NOT for fetching arbitrary web URLs, use web_fetch for those.
		Use this tool only when the URL points to a file in Nextcloud, for example https://cloud.example.com/index.php/f/12345 or https://cloud.example.com/f/12345.
		:param file_url: an internal Nextcloud file URL. The URL must agree with the pattern https://<host>/f/<fileId> or the pattern https://<host>/index.php/f/<fileId>.
		:return: text content of the file; for PDF and office documents (docx, doc, odt, rtf) the text in them
		"""
		# This tool does not check that the URL belongs to this instance. The check stays
		# permissive, because the set of known hosts can omit some URLs from
		# "trusted_domains". A similar check in web_fetch is more strict.
		return await get_file_content_from_int_link(nc, file_url)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_tree(path: str = '/', include_metadata = False, depth: int = 1):
		"""
		Get the file tree of the user (lists the folders and files the user has in Nextcloud Files)
		:param path: the folder to list. Default = / (the user's root folder), so there is no need to ask the user for a path. Set it to list a specific folder, e.g. one the user named or one from an earlier listing. It is relative to the root folder, without a /userid/files prefix
		:param include_metadata: include the etag, file/folder id, last modified times, etc. with the file/folder paths
		:param depth: how many directory levels should be included in output. Default = 1 (only specified directory). Min depth = 1, max depth = 5.
		:return:
		"""

		files_handle = AsyncFilesAPI(nc._session)
		fsnode_list = await files_handle.listdir(path, max(1, min(5, depth)))
		if include_metadata:
			return [format_fs_node(fsnode) for fsnode in fsnode_list]

		return [fsnode.user_path for fsnode in fsnode_list]

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def find_text_in_file(file_path: str, text: str, context_lines: int = 1):
		"""
		Find a text in one file, also in PDF and office documents, and get only the matching lines.
		Use it for files too large for get_file_content, or to find something without reading the whole file.
		To see more around a match, read those lines with get_file_content from_line and to_line.
		Ignores case; no wildcards or regular expressions.
		:param file_path: the path of the file
		:param text: the exact text to find, on one line, at least 2 characters
		:param context_lines: lines to show around each match, 0 to 3. Default = 1
		:return: "<line number>: <matching line>" and "<line number>- <line around it>"
		"""

		_validate_path(file_path)
		result = await find_text_in_file_at_path(nc, file_path, text, max(0, min(3, context_lines)))
		if context_lines > 3 and '\n' in result:
			result += '\n(at most 3 lines are shown around a match, read more with get_file_content from_line and to_line)'
		return result

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_folder_tree(depth: int):
		"""
		Get the folder tree of the user (lists only the folders the user has in Nextcloud Files)
		:param depth: the depth of the returned folder tree
		:return:
		"""

		return await nc.ocs('GET', '/ocs/v2.php/apps/files/api/v1/folder-tree', params={'depth': depth}, response_type='json')

	@tool
	@impulse(ImpulseRadius.EXTERNAL)
	# Whoever it reaches can read and copy it right away; revoking it later does not take that back.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(tree_count)
	async def create_public_sharing_link(path: str):
		"""
		Creates a public sharing link for a file or folder
		:param path: the path of the file or folder
		:return:
		"""

		_validate_path(path)
		response = await nc.ocs('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares', json={
					'path': path,
					'shareType': 3,
				})

		return response

	@tool
	@impulse(path_radius)
	@destructive_if(path_taken)
	@reversibility(path_write_reversibility)
	@item_count(1)
	async def upload_file(path: str, content: str):
		"""
		Upload or create a new file with text content
		If a file already exists at the path, it is overwritten entirely. Read it with get_file_content right before overwriting and make sure its current content is what you expect.
		:param path: the path where the file should be created (e.g., "/Documents/myfile.txt")
		:param content: the text content to write to the file
		:return: success confirmation
		"""
		_validate_path(path)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		response = await nc_dav_request(nc, 'PUT', _dav_file_url(nc, user_id, path), headers={
			"Content-Type": "text/plain",
		}, data=content)

		response.raise_for_status()
		return {"status": "success", "path": path}

	@tool
	@impulse(path_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def create_folder(path: str):
		"""
		Create a new folder
		:param path: the path of the folder to create (e.g., "/Documents/NewFolder")
		:return: success confirmation
		"""
		_validate_path(path)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		response = await nc_dav_request(nc, 'MKCOL', _dav_file_url(nc, user_id, path), headers={
			"Content-Type": "application/json",
		})

		response.raise_for_status()
		return {"status": "success", "path": path}

	@tool
	@impulse(transfer_radius)
	@destructive
	@reversibility(destination_write_reversibility)
	@item_count(transfer_count)
	async def move_file(source_path: str, destination_path: str):
		"""
		Move or rename a file or folder
		:param source_path: the current path of the file/folder (not URL-encoded)
		:param destination_path: the new path for the file/folder (not URL-encoded)
		:return: success confirmation
		"""
		_validate_path(source_path)
		_validate_path(destination_path)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		response = await nc_dav_request(nc, 'MOVE', _dav_file_url(nc, user_id, source_path), headers={
			"Destination": _dav_file_url(nc, user_id, destination_path),
		})

		response.raise_for_status()
		return {"status": "success", "from": source_path, "to": destination_path}

	@tool
	@impulse(transfer_radius)
	@destructive_if(destination_taken)
	@reversibility(destination_write_reversibility)
	@item_count(transfer_count)
	async def copy_file(source_path: str, destination_path: str):
		"""
		Copy a file or folder
		:param source_path: the path of the file/folder to copy (not URL-encoded)
		:param destination_path: the destination path (not URL-encoded)
		:return: success confirmation
		"""
		_validate_path(source_path)
		_validate_path(destination_path)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		response = await nc_dav_request(nc, 'COPY', _dav_file_url(nc, user_id, source_path), headers={
			"Destination": _dav_file_url(nc, user_id, destination_path),
		})

		response.raise_for_status()
		return {"status": "success", "from": source_path, "to": destination_path}

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_id_by_path(file_path: str) -> int:
		"""
		Resolve a file or folder path to its Nextcloud file ID.
		:param file_path: the path of the file/folder (e.g., "/Documents/my file.docx", not URL-encoded)
		:return: the numeric file ID
		"""
		return await resolve_file_id_by_path(nc, file_path)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_path_by_id(file_id: int) -> str:
		"""
		Resolve a Nextcloud file ID to its path (relative to the user's files root).
		:param file_id: the numeric file ID
		:return: the path of the file/folder
		"""
		user_id = await nc.user

		search_body = (
			'<?xml version="1.0" encoding="UTF-8"?>'
			'<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
			'<d:basicsearch>'
			'<d:select><d:prop><d:displayname/></d:prop></d:select>'
			f'<d:from><d:scope><d:href>/files/{user_id}</d:href><d:depth>infinity</d:depth></d:scope></d:from>'
			'<d:where>'
			'<d:eq>'
			'<d:prop><oc:fileid/></d:prop>'
			f'<d:literal>{file_id}</d:literal>'
			'</d:eq>'
			'</d:where>'
			'<d:orderby/>'
			'</d:basicsearch>'
			'</d:searchrequest>'
		)
		search_response = await nc_dav_request(
			nc,
			'SEARCH',
			f"{nc.app_cfg.endpoint}/remote.php/dav/",
			headers={"Content-Type": "text/xml; charset=utf-8"},
			data=search_body,
		)
		search_response.raise_for_status()

		root = ET.fromstring(search_response.text)
		href_element = root.find(".//{DAV:}response/{DAV:}href")
		if href_element is None or not href_element.text:
			raise Exception(f"Could not resolve path for file ID: {file_id}")

		href = unquote(href_element.text)
		prefix = f"/remote.php/dav/files/{user_id}"
		if href.startswith(prefix):
			return href[len(prefix):] or "/"
		return href

	@tool
	@impulse(transfer_radius)
	@reversibility(destination_write_reversibility)
	@item_count(1)
	async def convert_file(source_path: str, target_mime_type: str, destination_path: str | None = None):
		"""
		Convert a file from one MIME type to another (e.g., docx to pdf, jpg to png).
		Uses the Nextcloud files conversion API. It creates a new file, so do not use it to read a file:
		get_file_content returns the text of PDF and office documents.
		:param source_path: the path of the file to convert (e.g., "/Documents/file.docx")
		:param target_mime_type: the target MIME type (e.g., "application/pdf")
		:param destination_path: optional destination path for the converted file
		:return: information about the converted file
		"""
		user_id = await nc.user

		propfind_body = (
			'<?xml version="1.0" encoding="UTF-8"?>'
			'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
			'<d:prop><oc:fileid/></d:prop>'
			'</d:propfind>'
		)
		propfind_response = await nc_dav_request(
			nc,
			'PROPFIND',
			_dav_file_url(nc, user_id, source_path),
			headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "0"},
			data=propfind_body,
		)
		propfind_response.raise_for_status()

		root = ET.fromstring(propfind_response.text)
		fileid_element = root.find(".//{http://owncloud.org/ns}fileid")
		if fileid_element is None or not fileid_element.text:
			raise Exception(f"Could not resolve file ID for path: {source_path}")
		file_id = int(fileid_element.text)

		payload = {'fileId': file_id, 'targetMimeType': target_mime_type}
		if destination_path:
			payload['destination'] = destination_path

		return await nc.ocs(
			'POST',
			'/ocs/v2.php/apps/files/api/v1/convert',
			json=payload,
			response_type='json',
		)

	@tool
	@impulse(path_radius)
	@destructive
	@reversibility(deletion_reversibility)
	@item_count(tree_count)
	async def delete_file(path: str):
		"""
		Delete a file or folder
		:param path: the path of the file/folder to delete
		:return: success confirmation
		"""
		_validate_path(path)
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))["id"]

		response = await nc_dav_request(nc, 'DELETE', _dav_file_url(nc, user_id, path), headers={
			"Content-Type": "application/json",
		})

		response.raise_for_status()
		return {"status": "success", "deleted": path}

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_tags():
		"""
		List the system tags the current user can see.
		Use these names with add_tags and remove_tags; can_assign says whether
		the user may assign or remove each tag.
		:return: list of tags with their ids, names and assignability
		"""
		return await fetch_tags(nc)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_tags(file_paths: list[str]):
		"""
		Get the system tags assigned to one or more files or folders.
		:param file_paths: list of paths of files/folders relative to the user's files root
		:return: list with each path and the tags assigned to it
		"""
		paths = _normalize_file_paths(file_paths)
		file_ids = await resolve_file_ids(paths)
		result = []
		for path, file_id in zip(paths, file_ids):
			result.append({'path': path, 'tags': await fetch_file_tags(nc, file_id)})
		return result

	@tool
	@impulse(tags_radius)
	@destructive
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(tags_count)
	@confirmation_display(labels=tags_label)
	async def add_tags(file_paths: list[str], tags: list[str], create_missing: bool = False):
		"""
		Add tags (system tags) to one or more files or folders.
		Existing tags are matched by name regardless of capitalization. A missing tag
		is an error unless create_missing is set, in which case it is created as a
		public tag visible to everyone and deletable only by an admin.
		:param file_paths: list of paths of files/folders relative to the user's files root
		:param tags: list of tag names to add
		:param create_missing: whether to create missing tags as new public tags; default false
		:return: success confirmation with the paths and tags
		"""
		paths = _normalize_file_paths(file_paths)
		tag_names = _normalize_tag_names(tags)
		file_ids = await resolve_file_ids(paths)
		resolved_tags = await resolve_tags(tag_names, create_missing=create_missing, suggest_create=True)
		for file_id in file_ids:
			assigned = {tag['id'] for tag in await fetch_file_tags(nc, file_id)}
			for tag in resolved_tags:
				if tag['id'] not in assigned:
					await assign_file_tag(nc, file_id, tag['id'])
		return {"status": "success", "paths": paths, "tags": [tag['name'] for tag in resolved_tags]}

	@tool
	@impulse(tags_radius)
	@destructive
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(tags_count)
	@confirmation_display(labels=tags_label)
	async def remove_tags(file_paths: list[str], tags: list[str]):
		"""
		Remove tags (system tags) from one or more files or folders.
		Tags the files do not have are left alone.
		:param file_paths: list of paths of files/folders relative to the user's files root
		:param tags: list of tag names to remove
		:return: success confirmation with the paths and tags
		"""
		paths = _normalize_file_paths(file_paths)
		tag_names = _normalize_tag_names(tags)
		file_ids = await resolve_file_ids(paths)
		resolved_tags = await resolve_tags(tag_names, create_missing=False)
		for file_id in file_ids:
			assigned = {tag['id'] for tag in await fetch_file_tags(nc, file_id)}
			for tag in resolved_tags:
				if tag['id'] in assigned:
					await unassign_file_tag(nc, file_id, tag['id'])
		return {"status": "success", "paths": paths, "tags": [tag['name'] for tag in resolved_tags]}

	return [
		get_file_content,
		get_file_content_by_file_link,
		get_file_tree,
		find_text_in_file,
		get_folder_tree,
		get_file_id_by_path,
		get_file_path_by_id,
		create_public_sharing_link,
		upload_file,
		create_folder,
		move_file,
		copy_file,
		convert_file,
		delete_file,
		list_tags,
		get_file_tags,
		add_tags,
		remove_tags
	]

def get_category_name():
	return "Files"

async def is_available(nc: AsyncNextcloudApp):
	return True
