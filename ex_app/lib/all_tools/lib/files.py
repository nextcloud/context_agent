# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import os
import re
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Iterator
from contextlib import suppress
from urllib.parse import quote, unquote, urlparse

from nc_py_api import AsyncNextcloudApp
from nc_py_api._exceptions import NextcloudException
from nc_py_api.ex_app import LogLvl
from nc_py_api.files.files_async import AsyncFilesAPI, FsNode

from ex_app.lib.all_tools.lib import load_task_addins
from ex_app.lib.logger import log
from ex_app.lib.all_tools.lib.session import nc_dav_request

# todo: add multimodal support for the multimodal task type. That type needs a different
# maximum size.
# todo: https://github.com/nextcloud/context_agent/pull/211
TEXT_LIKE_MIMETYPE_PARTS = ('text/', 'application/json', 'application/xml', 'application/xhtml', '+xml', '+json')
MAX_FILE_SIZE = 100_000  # 100kB, approx. 25k tokens
# The types the Assistant app extracts text from, see AssistantService::parseTextFromFile().
# Additional types may be handled by selected file_text add-ins.
PARSEABLE_MIMETYPES = frozenset((
	'application/pdf',
	'application/msword',
	'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
	'application/vnd.oasis.opendocument.text',
	'text/rtf',
))
PARSE_FILE_URL = '/ocs/v2.php/apps/assistant/api/v1/parse-file'
MAX_ADDIN_FILE_SIZE = 20_000_000
MAX_ADDIN_TEXT_SIZE = 20_000_000
ADDIN_TIMEOUT = 15
PDFTOTEXT_PATH = '/usr/bin/pdftotext'


class AddinPermissionDenied(Exception):
	"""A document's permissions prohibit extraction."""


class AddinLimitExceeded(Exception):
	"""An add-in exceeded its resource limit."""


class PopplerPdfTextAddin:
	"""Extract PDF text with an optional, local Poppler executable."""

	def supports(self, mimetype: str) -> bool:
		return mimetype.split(';')[0].strip().lower() == 'application/pdf' and os.access(PDFTOTEXT_PATH, os.X_OK)

	@staticmethod
	async def _read_limited(process: asyncio.subprocess.Process, document: bytes) -> bytes:
		async def write_document() -> None:
			try:
				process.stdin.write(document)
				await process.stdin.drain()
			except (BrokenPipeError, ConnectionResetError):
				pass
			finally:
				process.stdin.close()

		writer = asyncio.create_task(write_document())
		output = bytearray()
		try:
			while chunk := await process.stdout.read(65536):
				output.extend(chunk)
				if len(output) > MAX_ADDIN_TEXT_SIZE:
					raise AddinLimitExceeded('PDF text exceeds the add-in output limit')
			await writer
			await process.wait()
			return bytes(output)
		finally:
			if not writer.done():
				writer.cancel()
				with suppress(asyncio.CancelledError):
					await writer

	async def extract(self, document: bytes) -> str | None:
		process = await asyncio.create_subprocess_exec(
			PDFTOTEXT_PATH, '-enc', 'UTF-8', '-layout', '-', '-',
			stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
		)
		try:
			output = await asyncio.wait_for(self._read_limited(process, document), timeout=ADDIN_TIMEOUT)
		except TimeoutError as error:
			if process.returncode is None:
				process.kill()
			await process.wait()
			raise AddinLimitExceeded('PDF extraction exceeded the time limit') from error
		except BaseException:
			if process.returncode is None:
				process.kill()
			await process.wait()
			raise
		if process.returncode == 3:
			raise AddinPermissionDenied('PDF permissions do not allow text extraction')
		if process.returncode != 0 or not output:
			return None
		try:
			return output.decode('utf-8')
		except UnicodeDecodeError:
			return None


def _file_text_addins_for(mimetype: str) -> list:
	addins = []
	for addin in load_task_addins('file_text', {'poppler': PopplerPdfTextAddin}):
		try:
			if addin.supports(mimetype):
				addins.append(addin)
		except Exception:
			continue
	return addins


async def _parse_with_addins(
	nc: AsyncNextcloudApp, mimetype: str, file_path: str | None, file_id: int | None,
) -> str | None:
	addins = _file_text_addins_for(mimetype)
	if not addins:
		return None
	files_handle = AsyncFilesAPI(nc._session)
	try:
		node = await (files_handle.by_path(file_path) if file_path is not None else files_handle.by_id(file_id))
		if node is None or node.is_dir:
			return None
		size = node.info.content_length
		if not isinstance(size, int) or size > MAX_ADDIN_FILE_SIZE:
			return None
		user_id = (await nc.ocs('GET', '/ocs/v2.php/cloud/user'))['id']
		url = f"{nc.app_cfg.endpoint}/remote.php/dav/files/{quote(user_id, safe='')}/{quote(node.user_path.lstrip('/'))}"
		response = await nc_dav_request(nc, 'GET', url, stream=True)
		try:
			response.raise_for_status()
			document = bytearray()
			async for chunk in await response.iter_content(chunk_size=65536):
				document.extend(chunk)
				if len(document) > MAX_ADDIN_FILE_SIZE:
					return None
		finally:
			await response.close()
		document = bytes(document)
	except Exception:
		return None
	for addin in addins:
		try:
			text = await addin.extract(document)
		except (AddinPermissionDenied, AddinLimitExceeded) as error:
			raise RuntimeError(str(error)) from error
		except Exception:
			continue
		if not isinstance(text, str) or not text:
			continue
		if len(text.encode('utf-8')) > MAX_ADDIN_TEXT_SIZE:
			raise RuntimeError('Document text exceeds the add-in output limit')
		return text
	return None

# Text search in a file: only the matching lines are returned, so the file can be much larger
SEARCH_MAX_FILE_SIZE = 20_000_000
SEARCH_MAX_MATCHES = 50
# Matches stop being added once the output passes this many characters
SEARCH_MAX_OUTPUT_LENGTH = 25_000
SEARCH_MAX_LINE_LENGTH = 300
SEARCH_FILE_TIMEOUT = 60
SEARCH_MIN_TEXT_LENGTH = 2
# Without it the model tries every other tool that might read the file
SEARCH_NO_OTHER_WAY = 'The other tools cannot read it either, so tell the user.'
# Added to the "too large" errors, so the model knows what to do next
SEARCH_INSTEAD = 'Find lines in it with find_text_in_file instead.'
# For a file read by its link: the error is followed by the node info, which has the path
SEARCH_BY_ID_INSTEAD = 'Find lines in it with find_text_in_file, by the path in the node info below'

# Match only against the path of the URL. The path must end with the file ID. Thus a
# `/f/<digits>` part in the middle of a path or in the query string is not a file link.
_FILE_ID_SUFFIX_RE = re.compile(r'/(index\.php/)?f/(\d+)/?$')

# The set of the known Nextcloud base URLs. The URLs are lowercase and have no scheme.
# The code fills this set at the first use that gets the public URL from app_api.
_nc_hosts: set[str] | None = None


def _strip_scheme(url: str) -> str:
	"""Remove the http(s):// scheme from a URL for scheme-agnostic comparison."""
	return re.sub(r'^https?://', '', url).rstrip('/')


def _split_authority_path(value: str) -> tuple[str, str]:
	"""Divide *value* into an authority and a path with `urlparse`.

	This function accepts a full URL, for example `https://host/p`. It also accepts a
	Nextcloud base entry that has no scheme, for example `host[:port][/path]`. If the
	value has no scheme, the function adds two slashes at the start. Then `urlparse`
	reads the first part as the authority and not as the path.

	The authority is `host[:port]` in lowercase. The function does not add a default
	port. Thus a value with the port `:443` or `:80` does not match a value without
	that port. This result is satisfactory, because both values come from the URLs in
	the Nextcloud configuration.

	The function compares the two hosts as exact strings. Thus an IDN host must have
	the same form (Unicode or punycode) in both values.
	"""
	parsed = urlparse(value if '://' in value else '//' + value)
	host = (parsed.hostname or '').lower()
	if not host:
		return '', ''
	authority = f'{host}:{parsed.port}' if parsed.port is not None else host
	return authority, parsed.path.rstrip('/')


def _matches_nc_base(url: str, nc_base: str) -> bool:
	"""Check if *url* is part of a known Nextcloud base. The two values can have no scheme.

	The host and the port must match exactly. Thus `cloud.example.com` does not match a
	similar host such as `cloud.example.com.evil.net` or `cloud.example.commercial.com`.
	If the Nextcloud base contains a path, the URL must be at that path or below it.
	A Nextcloud base contains a path when the server operates in a sub-path.
	"""
	nc_authority, nc_path = _split_authority_path(nc_base)
	if not nc_authority:
		return False
	url_authority, url_path = _split_authority_path(url)
	if url_authority != nc_authority:
		return False
	if not nc_path:
		return True
	return url_path == nc_path or url_path.startswith(nc_path + '/')


async def _get_nc_hosts(nc: AsyncNextcloudApp) -> set[str]:
	"""Make and cache the set of the known Nextcloud base URLs. These URLs have no scheme.

	The sources are the endpoint of the app and the `overwrite.cli.url` configuration.
	If the request to app_api fails, the result is not cached. The next call tries again.
	"""
	global _nc_hosts
	if _nc_hosts is not None:
		return _nc_hosts

	hosts = set()

	# 1. The NEXTCLOUD_URL environment variable. This is the URL of the deployment of
	# the ExApp.
	hosts.add(_strip_scheme(nc.app_cfg.endpoint).lower())

	# 2. The public URL from `overwrite.cli.url`. The absolute-URL endpoint of app_api
	# supplies this URL.
	try:
		info = await nc.ocs('GET', '/ocs/v1.php/apps/app_api/api/v1/info/nextcloud_url/absolute', params={'url': ''})
		abs_url = info.get('absolute_url', '')
		if abs_url:
			hosts.add(_strip_scheme(abs_url).lower())
	except Exception:
		await log(nc, LogLvl.WARNING, 'Could not fetch Nextcloud absolute URL from app_api, using only NEXTCLOUD_URL for internal link detection')
		return hosts

	_nc_hosts = hosts
	await log(nc, LogLvl.DEBUG, f'Known NC hosts for internal link detection: {_nc_hosts}')
	return _nc_hosts


async def is_known_nc_host(nc: AsyncNextcloudApp, url: str) -> bool:
	"""Check whether the URL points to the host of this Nextcloud instance.

	The scheme of the URL has no effect on the result.
	"""
	if not url:
		return False
	nc_hosts = await _get_nc_hosts(nc)
	return any(_matches_nc_base(url, host) for host in nc_hosts)


async def is_an_internal_file_link(nc: AsyncNextcloudApp, url: str) -> bool:
	"""Check whether the URL is an internal file link of this Nextcloud instance."""
	return bool(_FILE_ID_SUFFIX_RE.search(urlparse(url).path)) and await is_known_nc_host(nc, url)


def get_file_id_from_file_url(file_url: str) -> int:
	"""Extract the numeric file ID from a Nextcloud-internal file URL."""
	match = _FILE_ID_SUFFIX_RE.search(urlparse(file_url).path)
	if match:
		return int(match.group(2))
	raise Exception("Not a valid nextcloud file URL")


async def get_file_id_by_path(nc: AsyncNextcloudApp, file_path: str) -> int:
	"""Resolve a path in the current user's files to its numeric file ID.

	The path is taken literally first. If no file has that name and the path holds
	%-escapes (e.g. `my%20file.docx` copied from a URL), the decoded path is tried too.
	"""
	_reject_traversal(file_path)
	user_id = await nc.user
	file_id = await _propfind_file_id(nc, user_id, file_path)
	if file_id is not None:
		return file_id
	decoded_path = unquote(file_path)
	if decoded_path == file_path:
		raise Exception(f"File not found: {file_path}")
	# Check again: `%2e%2e` decodes to `..`
	_reject_traversal(decoded_path)
	file_id = await _propfind_file_id(nc, user_id, decoded_path)
	if file_id is None:
		raise Exception(f"File not found: {file_path} (also tried the decoded path {decoded_path})")
	return file_id


def _reject_traversal(file_path: str) -> None:
	if any(segment in ('.', '..') for segment in file_path.split('/')):
		raise ValueError(f'Invalid path (traversal not allowed): {file_path!r}')


async def _propfind_file_id(nc: AsyncNextcloudApp, user_id: str, file_path: str) -> int | None:
	"""Return the file ID at the literal path, or None if nothing exists there."""
	propfind_body = (
		'<?xml version="1.0" encoding="UTF-8"?>'
		'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
		'<d:prop><oc:fileid/></d:prop>'
		'</d:propfind>'
	)
	propfind_response = await nc_dav_request(
		nc,
		'PROPFIND',
		# Escaped, so `#`, `?` and `%` stay part of the name, and `%2e%2e` cannot turn into `..`
		f"{nc.app_cfg.endpoint}/remote.php/dav/files/{quote(user_id, safe='')}/{quote(file_path.lstrip('/'))}",
		headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "0"},
		data=propfind_body,
	)
	if propfind_response.status_code == 404:
		return None
	propfind_response.raise_for_status()

	root = ET.fromstring(propfind_response.text)
	fileid_element = root.find(".//{http://owncloud.org/ns}fileid")
	if fileid_element is None or not fileid_element.text:
		raise Exception(f"Could not resolve file ID for path: {file_path}")
	return int(fileid_element.text)


def format_fs_node(fsnode: FsNode) -> dict:
	# todo: permissions info
	return {
		'path': fsnode.user_path,
		'file_id': fsnode.info.fileid,
		'etag': fsnode.etag.replace('"', '').replace("'", ''),
		'bytes': fsnode.info.size,
		'creation_date': fsnode.info.creation_date.isoformat(),
		'last_modified': fsnode.info.last_modified.isoformat(),
		'mimetype': fsnode.info.mimetype,
		'is_shared': fsnode.is_shared,
		'is_favourite': fsnode.info.favorite,
		'is_version': fsnode.info.is_version,
		'trash_info': {
			'in_trash': fsnode.info.in_trash,
			**({
				'trashbin_filename': fsnode.info.trashbin_filename,
				'original_location': fsnode.info.trashbin_original_location,
				'deletion_time': fsnode.info.trashbin_deletion_time,
			} if fsnode.info.in_trash else {}),
		},
		'lock_info': {
			'is_locked': fsnode.lock_info.is_locked,
			**({
				'owner': fsnode.lock_info.owner,
				'owner_display_name': fsnode.lock_info.owner_display_name,
				'type': fsnode.lock_info.type.name,
				'creation_time': fsnode.lock_info.lock_creation_time,
				'ttl': fsnode.lock_info.lock_ttl,
				'locked_by_app': fsnode.lock_info.owner_editor,
			} if fsnode.lock_info.is_locked else {}),
		},
	}


async def get_file_node(nc: AsyncNextcloudApp, file_id: int) -> FsNode:
	files_handle = AsyncFilesAPI(nc._session)
	node = await files_handle.by_id(file_id)
	if not node:
		raise RuntimeError(f'No file/folder found with id: {file_id}')
	return node


def is_parseable(mimetype: str) -> bool:
	"""Whether Assistant or a selected add-in can extract this file type."""
	return mimetype.split(';')[0].strip().lower() in PARSEABLE_MIMETYPES or bool(_file_text_addins_for(mimetype))


async def parse_file_text(
	nc: AsyncNextcloudApp, file_path: str | None = None, file_id: int | None = None, mimetype: str | None = None,
) -> str:
	"""The text of a PDF or office document, extracted as the current user.

	Unlike a conversion, this creates no file. RuntimeError if the text cannot be extracted.
	"""
	if mimetype is not None:
		text = await _parse_with_addins(nc, mimetype, file_path, file_id)
		if text is not None:
			return text
		if mimetype.split(';')[0].strip().lower() not in PARSEABLE_MIMETYPES:
			raise RuntimeError('No selected add-in could extract text from this file type')
	params = {'filePath': file_path} if file_path is not None else {'fileId': file_id}
	try:
		return (await nc.ocs('POST', PARSE_FILE_URL, json=params))['parsedText']
	except NextcloudException as e:
		reason = str(e)
		# The Assistant app sends the reason, e.g. "File not found.", as the OCS data
		try:
			data = e.response.json()['ocs']['data']
			if isinstance(data, str) and data:
				reason = data
		except (AttributeError, KeyError, TypeError, ValueError):  # noqa: S110
			pass
		raise RuntimeError(f'Could not extract the text of the file: {reason}') from e


async def get_file_contents(nc: AsyncNextcloudApp, fsnode: FsNode) -> str:
	"""
	The text of a file; for PDF and office documents the text extracted from them.

	RuntimeError: just return the metadata to the model since the node is one of the following:
		- a folder
		- very large in size
		- non-text mimetype
		- a document whose text cannot be extracted
	"""
	if fsnode.is_dir:
		raise RuntimeError('Folder found at the given file id, skipping download')
	if is_parseable(fsnode.info.mimetype):
		text = await parse_file_text(nc, file_id=fsnode.info.fileid, mimetype=fsnode.info.mimetype)
		# The limit is for the text, a PDF is often much larger than its text
		size = len(text.encode('utf-8'))
		if size > MAX_FILE_SIZE:
			raise RuntimeError(
				f'The text of file id {fsnode.info.fileid} is too large to return at {size} bytes, '
				f'the limit is {MAX_FILE_SIZE} bytes. {SEARCH_BY_ID_INSTEAD}'
			)
		return text
	if fsnode.info.content_length > MAX_FILE_SIZE:
		raise RuntimeError(
			f'File id {fsnode.info.fileid} is too large to download at {fsnode.info.content_length} bytes, '
			f'the limit is {MAX_FILE_SIZE} bytes. {SEARCH_BY_ID_INSTEAD}'
		)
	if not any(t in fsnode.info.mimetype for t in TEXT_LIKE_MIMETYPE_PARTS):
		raise RuntimeError(f'File id {fsnode.info.fileid} is of content type {fsnode.info.mimetype} so cannot be displayed as text')
	files_handle = AsyncFilesAPI(nc._session)
	return (await files_handle.download(fsnode)).decode(encoding='utf-8', errors='ignore')


async def get_file_content_from_int_link(nc: AsyncNextcloudApp, url: str) -> str:
	file_id = get_file_id_from_file_url(url)
	fsnode = await get_file_node(nc, file_id)

	try:
		return await get_file_contents(nc, fsnode)
	except RuntimeError as e:
		return f'Failed to download the file/folder: {e}.\nMore info about the node:{format_fs_node(fsnode)}'


async def count_file_tree(nc: AsyncNextcloudApp, path: str, count_limit: int) -> int:
	"""How many files and folders the node at this path holds, itself included.

	Walks the tree one level at a time and stops once ``count_limit`` is reached,
	so a deletion of a huge folder costs a few listings rather than all of them. A
	path that does not exist holds nothing.
	"""
	files_handle = AsyncFilesAPI(nc._session)
	try:
		node = await files_handle.by_path(path)
	except NextcloudException as e:
		if e.status_code == 404:
			return 0
		raise
	if node is None:
		return 0
	count = 1
	pending = [node] if node.is_dir else []
	while pending and count < count_limit:
		for child in await files_handle.listdir(pending.pop(), depth=1):
			count += 1
			if child.is_dir:
				pending.append(child)
	return min(count, count_limit)


async def count_shared_tree(nc: AsyncNextcloudApp, path: str, count_limit: int) -> int:
	"""How many files and folders sharing this path exposes: the node itself and,
	for a folder, everything in it."""
	if not isinstance(path, str) or any(segment in ('.', '..') for segment in path.split('/')):
		raise ValueError(f'Invalid path: {path!r}')
	return await count_file_tree(nc, path, count_limit)


async def count_share_tree(nc: AsyncNextcloudApp, share_id, count_limit: int) -> int:
	"""How many files and folders an existing share exposes. A share whose node
	cannot be found still counts as the one item it is."""
	share = await nc.ocs('GET', f'/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}')
	if isinstance(share, list):
		share = share[0] if share else {}
	path = share.get('path')
	if not path:
		return 1
	return max(await count_shared_tree(nc, path, count_limit), 1)


async def trash_enabled(nc: AsyncNextcloudApp) -> bool:
	"""Whether deleted files end up in a trash bin they can be restored from."""
	files_capabilities = (await nc.capabilities).get('files') or {}
	return bool(files_capabilities.get('undelete'))


async def _read_searchable_text(nc: AsyncNextcloudApp, node: FsNode) -> str:
	"""The text of a file to search in. RuntimeError with the reason if it cannot be searched."""
	if node.is_dir:
		raise RuntimeError('it is a folder, list its files with get_file_tree and search them one by one')
	if is_parseable(node.info.mimetype):
		text = await parse_file_text(nc, file_id=node.info.fileid, mimetype=node.info.mimetype)
		if len(text.encode('utf-8')) > SEARCH_MAX_FILE_SIZE:
			raise RuntimeError(
				f'its text is larger than the limit of {SEARCH_MAX_FILE_SIZE} bytes. {SEARCH_NO_OTHER_WAY}'
			)
	else:
		text_like = any(t in node.info.mimetype for t in TEXT_LIKE_MIMETYPE_PARTS)
		# Nextcloud has no type for some text files, e.g. *.log, so those are checked by their content
		if not text_like and node.info.mimetype != 'application/octet-stream':
			raise RuntimeError(f'it is of content type {node.info.mimetype}, which has no text to search')
		if node.info.content_length > SEARCH_MAX_FILE_SIZE:
			raise RuntimeError(f'it is larger than the limit of {SEARCH_MAX_FILE_SIZE} bytes. {SEARCH_NO_OTHER_WAY}')
		content = await AsyncFilesAPI(nc._session).download(node)
		if text_like:
			text = content.decode('utf-8', errors='replace')
		else:
			try:
				text = content.decode('utf-8')
			except UnicodeDecodeError:
				text = None
			if text is None or '\0' in text:
				raise RuntimeError(f'it is of content type {node.info.mimetype} and its content is not text')
	return text


def _original_position(line: str, position: int) -> int:
	"""The index in a line of the character at a position of the casefolded line, which can be longer, e.g. ß -> ss."""
	if len(line.casefold()) == len(line):
		return position
	folded_length = 0
	for index, char in enumerate(line):
		folded_length += len(char.casefold())
		if folded_length > position:
			return index
	return len(line)


def _shorten_line(line: str, position: int) -> str:
	"""A line cut to SEARCH_MAX_LINE_LENGTH characters around a match at a position of the casefolded line."""
	if len(line) <= SEARCH_MAX_LINE_LENGTH:
		return line
	position = _original_position(line, position)
	start = max(0, min(position - SEARCH_MAX_LINE_LENGTH // 3, len(line) - SEARCH_MAX_LINE_LENGTH))
	end = start + SEARCH_MAX_LINE_LENGTH
	return ('…' if start > 0 else '') + line[start:end] + ('…' if end < len(line) else '')


def _lines(text: str) -> Iterator[str]:
	"""The lines of a text one at a time.

	As in a text editor they end only at a line feed, so the line numbers are the ones a person sees.
	"""
	start = 0
	while start < len(text):
		end = text.find('\n', start)
		if end == -1:
			end = len(text)
		yield text[start:end].removesuffix('\r')
		start = end + 1


def _matching_lines(text: str, needle: str, context_lines: int) -> tuple[list[str], int, int]:
	"""The output lines for the first matches in a text, how many matches there are and how many are shown.

	Matches are shown up to SEARCH_MAX_MATCHES, and until the output passes SEARCH_MAX_OUTPUT_LENGTH characters.
	"""
	output = []
	length = 0
	count = 0
	shown = 0
	before = deque(maxlen=context_lines)
	after = 0
	for number, line in enumerate(_lines(text), 1):
		position = line.casefold().find(needle)
		if position != -1:
			count += 1
		full = shown == SEARCH_MAX_MATCHES or length > SEARCH_MAX_OUTPUT_LENGTH
		if position != -1 and not full:
			shown += 1
			added = [f'{n}- {_shorten_line(previous, 0)}' for n, previous in before]
			added.append(f'{number}: {_shorten_line(line, position)}')
			before.clear()
			after = context_lines
		elif after:
			added = [f"{number}{':' if position != -1 else '-'} {_shorten_line(line, max(position, 0))}"]
			after -= 1
		else:
			if not full:
				before.append((number, line))
			continue
		output += added
		length += sum(len(entry) + 1 for entry in added)
	return output, count, shown


async def find_text_in_file(nc: AsyncNextcloudApp, file_path: str, text: str, context_lines: int = 1) -> str:
	"""Find a text in one file, also in a PDF or office document, and describe the matching lines.

	Only the matching lines are returned, so a file much larger than MAX_FILE_SIZE can be searched.
	"""
	needle = text.strip().casefold()
	if len(needle) < SEARCH_MIN_TEXT_LENGTH:
		raise ValueError(f'The text to find must have at least {SEARCH_MIN_TEXT_LENGTH} characters')
	if '\n' in needle or '\r' in needle:
		raise ValueError('The text to find must be on one line')
	try:
		node = await AsyncFilesAPI(nc._session).by_path(file_path)
	except NextcloudException as e:
		if e.status_code == 404:
			return f'Not found: {file_path}'
		raise
	try:
		file_text = await asyncio.wait_for(_read_searchable_text(nc, node), SEARCH_FILE_TIMEOUT)
	except TimeoutError:
		return (
			f'Cannot search {file_path}: reading it took longer than {SEARCH_FILE_TIMEOUT} seconds. '
			+ SEARCH_NO_OTHER_WAY
		)
	except (RuntimeError, NextcloudException) as e:
		return f'Cannot search {file_path}: {e}'

	lines, count, shown = _matching_lines(file_text, needle, context_lines)
	if not count:
		return f'No matches in {file_path}.'
	output = [f'{count} matching lines in {file_path}:', *lines]
	if shown < count:
		advice = 'search for a more specific text'
		# Cut by the output length, not by the number of matches
		if shown < SEARCH_MAX_MATCHES and context_lines:
			advice += ' or with fewer context_lines'
		output.append(f'(only the first {shown} are shown, {advice})')
	return '\n'.join(output)
