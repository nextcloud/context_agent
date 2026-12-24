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
	destructive,
	destructive_if,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.files import (
	MAX_FILE_SIZE,
	count_file_tree,
	format_fs_node,
	get_file_content_from_int_link,
	get_file_id_by_path as resolve_file_id_by_path,
	get_file_id_from_file_url,
	is_parseable,
	parse_file_text,
	trash_enabled,
)
from ex_app.lib.all_tools.lib.scope import file_id_item, file_path_item, filter_files_in_scope, scoped, unscoped
from ex_app.lib.all_tools.lib.session import nc_dav_request


def _validate_path(path: str) -> str:
	"""Reject path traversal attempts in a user-supplied file path."""
	if not isinstance(path, str):
		raise ValueError(f'Invalid path: {path!r}')
	for segment in path.split('/'):
		if segment in ('.', '..'):
			raise ValueError(f'Invalid path (traversal not allowed): {path!r}')
	return path


def _dav_file_url(nc: AsyncNextcloudApp, user_id: str, path: str) -> str:
	"""The user's DAV URL of a path, escaped: `#`, `?` and `%` stay in the name, and it is ASCII for headers."""
	return f"{nc.app_cfg.endpoint}/remote.php/dav/files/{quote(user_id, safe='')}/{quote(path.lstrip('/'))}"


def _file_path_scope(file_path):
	return file_path_item(file_path)


def _path_scope(path='/'):
	return file_path_item(path)


def _transfer_scope(source_path, destination_path):
	return [file_path_item(source_path), file_path_item(destination_path)]


def _convert_scope(source_path, destination_path=None):
	# without a destination the result goes into the folder of the source, which
	# is not in scope when only the source itself is
	return _transfer_scope(source_path, destination_path or source_path.rstrip('/').rpartition('/')[0])


def _file_link_scope(file_url):
	return file_id_item(get_file_id_from_file_url(file_url))


def _file_id_scope(file_id):
	return file_id_item(file_id)


async def get_tools(nc: AsyncNextcloudApp):

	async def path_radius(path):
		"""Who the file or folder at this path is already shared with, directly or through a parent."""
		return await file_path_radius(nc, path)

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

	@tool
	@scoped(_file_path_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_content(file_path: str):
		"""
		Get the content of a nextcloud-internal file of the current user.
		For PDF and office documents (docx, doc, odt, rtf) it returns the text in them.
		:param file_path: the path of the file
		:return: the content of the file
		"""

		_validate_path(file_path)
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
					return f'Failed to read the file: it is too large to download at {length} bytes, the limit is {MAX_FILE_SIZE} bytes'
				# Without a Content-Length the size is only known while reading
				content = b''
				async for chunk in await response.iter_content(chunk_size=8192):
					content += chunk
					if len(content) > MAX_FILE_SIZE:
						return f'Failed to read the file: it is too large to download, the limit is {MAX_FILE_SIZE} bytes'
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
			return f'Failed to read the file: its text is too large to return at {size} bytes, the limit is {MAX_FILE_SIZE} bytes'
		return text

	@tool
	@scoped(_file_link_scope)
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
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_file_tree(path: str = '/', include_metadata = False, depth: int = 1):
		"""
		Get the file tree of the user (lists the folders and files the user has in Nextcloud Files)
		Folders are always listed; files only if you have access to them.
		:param path: the folder to list. Default = / (the user's root folder), so there is no need to ask the user for a path. Set it to list a specific folder, e.g. one the user named or one from an earlier listing. It is relative to the root folder, without a /userid/files prefix
		:param include_metadata: include the etag, file/folder id, last modified times, etc. with the file/folder paths
		:param depth: how many directory levels should be included in output. Default = 1 (only specified directory). Min depth = 1, max depth = 5.
		:return:
		"""

		files_handle = AsyncFilesAPI(nc._session)
		fsnode_list = await files_handle.listdir(path, max(1, min(5, depth)))
		# folder names are listed like boards or calendars, files only where the scope allows
		files_in_scope = await filter_files_in_scope(nc, [n.user_path for n in fsnode_list if not n.is_dir])
		hidden_folders = sorted({
			'/' + n.user_path.rpartition('/')[0] for n in fsnode_list
			if not n.is_dir and n.user_path not in files_in_scope
		})
		fsnode_list = [n for n in fsnode_list if n.is_dir or n.user_path in files_in_scope]
		entries = [format_fs_node(fsnode) for fsnode in fsnode_list] if include_metadata else [fsnode.user_path for fsnode in fsnode_list]
		if not hidden_folders:
			return entries
		# so the agent can ask for what it was not shown instead of taking the folders for empty
		return {
			'entries': entries,
			'not_listed': 'Files in these folders are outside your scope and not listed: ' + ', '.join(hidden_folders)
				+ '. If the user wants them, call request_access with app "files" and item "path:<folder>", or "path:<file>" for a single file.',
		}

	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def find_file_by_name(name: str):
		"""
		Find files and folders by name anywhere in the user's files, also outside the folders you have access to.
		Use it to locate a file the user names, then read it, or ask for access to it if you have none.
		:param name: a part of the file or folder name, case-insensitive
		:return: the paths of at most 50 matches, nothing else about them
		"""
		name = name.strip()
		if not name:
			raise ValueError('Give a part of the name to look for')
		matches = await AsyncFilesAPI(nc._session).find(['like', 'name', f'%{name}%'])
		# % and _ in the name are wildcards to the search, so the name is matched once more as typed
		wanted = name.casefold()
		return [node.user_path for node in matches if wanted in node.name.casefold()][:50]

	@tool
	@unscoped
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
	@scoped(_path_scope)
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
	@scoped(_path_scope)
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
	@scoped(_path_scope)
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
	@scoped(_transfer_scope)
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
	@scoped(_transfer_scope)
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
	@scoped(_file_path_scope)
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
	@scoped(_file_id_scope)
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
	@scoped(_convert_scope)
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
	@scoped(_path_scope)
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

	return [
		get_file_content,
		get_file_content_by_file_link,
		get_file_tree,
		find_file_by_name,
		get_folder_tree,
		get_file_id_by_path,
		get_file_path_by_id,
		create_public_sharing_link,
		upload_file,
		create_folder,
		move_file,
		copy_file,
		convert_file,
		delete_file
	]

def get_category_name():
	return "Files"

async def is_available(nc: AsyncNextcloudApp):
	return True
