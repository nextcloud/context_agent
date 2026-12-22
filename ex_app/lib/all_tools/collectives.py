# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import json
import re
from typing import Optional
from urllib.parse import quote
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	destructive,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.scope import add_created_item, new_item_in, scoped, unscoped
from ex_app.lib.all_tools.lib.session import nc_dav_request

# Nextcloud Circles member types (same values as in circles.py)
TYPE_GROUP = 2
TYPE_MAIL = 4
TYPE_CIRCLE = 16

# Unlike the other write tools, which append their AI note to a value they create,
# update_page_content replaces a whole page the agent usually read back first - so the
# note has to be stripped before it is re-appended, or it stacks once per edit.
_AI_DISCLAIMER = '> ℹ️ **This page was edited with the help of Nextcloud AI Assistant.**'

# Matches only our own note, on a line of its own, together with the newlines around it.
# Anchored to line starts so a blockquote elsewhere on the page is never touched, and
# tolerant of the emoji or its variation selector being dropped and of the emphasis
# markers being backslash-escaped, since the page may come back through a markdown
# serializer between two edits.
_DISCLAIMER_RE = re.compile(
	r'(?P<before>\n*)'
	r'^[ \t]*>[ \t]*(?:\u2139\ufe0f?[ \t]*)?\\?\*\\?\*'
	r'This page was edited with the help of Nextcloud AI Assistant\.?'
	r'\\?\*\\?\*[ \t]*\r?$'
	r'(?P<after>\n*)',
	re.MULTILINE,
)


def _close_gap(match) -> str:
	# Removing the note leaves the blank lines from both of its sides stacked together.
	# Rejoin with one blank line when it sat between two blocks, and with nothing when it
	# sat at the very start or end. Only this seam is touched: blank runs elsewhere on the
	# page are left alone, since they are significant inside fenced code blocks.
	if match.group('before') and match.group('after'):
		return '\n\n'
	return ''


def _strip_ai_disclaimer(markdown: str) -> str:
	return _DISCLAIMER_RE.sub(_close_gap, markdown)


def _collective_scope(collective_id):
	return 'collectives', f'collective:{int(collective_id)}'


async def get_tools(nc: AsyncNextcloudApp):

	async def get_collective(collective_id):
		payload = await nc.ocs('GET', '/ocs/v2.php/apps/collectives/api/v1.0/collectives')
		# The endpoint wraps the list in a 'collectives' key.
		collectives = payload.get('collectives') if isinstance(payload, dict) else payload
		collective = next((c for c in collectives or [] if str(c.get('id')) == str(collective_id)), None)
		if collective is None:
			raise ValueError(f'No collective with id {collective_id!r}')
		return collective

	async def collective_radius(collective_id):
		"""A collective belongs to a team; if it also carries a public link, it reaches further."""
		collective = await get_collective(collective_id)
		if collective.get('shareToken'):
			return ImpulseRadius.EXTERNAL
		return ImpulseRadius.GROUP

	def _subtree_size(pages, page_id, count_limit) -> int:
		"""The page and every page below it, counted no further than count_limit."""
		children = {}
		for page in pages:
			children.setdefault(str(page.get('parentId')), []).append(str(page.get('id')))
		count = 0
		pending = [str(page_id)]
		while pending and count < count_limit:
			current = pending.pop()
			count += 1
			pending.extend(children.get(current, []))
		return count

	async def list_pages(collective_id, trash=False):
		path = '/pages/trash' if trash else '/pages'
		payload = await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}{path}')
		pages = payload.get('pages') if isinstance(payload, dict) else payload
		return pages or []

	def _find_page(pages, page_id, kind='page'):
		page = next((p for p in pages if str(p.get('id')) == str(page_id)), None)
		# Pages are listed per collective, so a page id from another collective is not
		# found here rather than named under the wrong collective.
		if page is None:
			raise ValueError(f'No {kind} with id {page_id!r}')
		return page

	async def page_subtree_size(collective_id, page_id, count_limit=None):
		"""Trashing a page takes its subpages along."""
		return _subtree_size(await list_pages(collective_id), page_id, count_limit)

	async def collective_page_count(collective_id):
		"""Trashing a collective takes every page in it along."""
		return len(await list_pages(collective_id))

	async def new_collective_radius(name):
		"""Who a new collective reaches.

		Usually it starts a fresh team with only the user in it. But when a team of that
		name already exists and the user administers it, Collectives builds the collective
		on that team instead, and everyone already in it gets access. So an existing team,
		if there is one, decides the reach.
		"""
		# Collectives matches on the sanitised name, ignoring case.
		wanted = re.sub(r'[*|\\:"<>?]', '', (name or '').replace('/', '-')).strip(' .').lower()
		circles = await nc.ocs('GET', '/ocs/v2.php/apps/circles/circles')
		circle = next((c for c in circles or [] if wanted in (
			str(c.get('name') or '').lower(), str(c.get('sanitizedName') or '').lower())), None)
		if circle is None:
			return ImpulseRadius.SELF
		members = await nc.ocs('GET', f"/ocs/v2.php/apps/circles/circles/{circle.get('id') or circle.get('singleId')}/members")
		user_id = await nc.user
		radius = ImpulseRadius.SELF
		for member in members or []:
			member_type = member.get('userType')
			if member_type == TYPE_MAIL:
				radius = max(radius, ImpulseRadius.EXTERNAL)
			elif member_type in (TYPE_GROUP, TYPE_CIRCLE) or member.get('userId') != user_id:
				radius = max(radius, ImpulseRadius.GROUP)
		return radius

	async def trashed_subtree_size(collective_id, page_id):
		"""Deleting or restoring a trashed page acts on the subpages trashed with it.

		The trash only lists top-level entries: a page with subpages sits there as one
		folder, listed by its Readme.md, and its subpages are not listed at all. Since
		they cannot be counted, such a page is an unknown count.
		"""
		page = _find_page(await list_pages(collective_id, trash=True), page_id, 'trashed page')
		if page.get('fileName') == 'Readme.md':
			return None
		return 1

	async def collective_and_pages(collective_id, trash=False):
		return await asyncio.gather(get_collective(collective_id), list_pages(collective_id, trash=trash))

	async def collective_label(collective_id):
		return {'collective': (await get_collective(collective_id)).get('name')}

	async def page_label(collective_id, page_id):
		"""Name the page by what Collectives holds under these ids, not by the title the call sets."""
		collective, pages = await collective_and_pages(collective_id)
		return {'page': _find_page(pages, page_id).get('title'), 'collective': collective.get('name')}

	async def parent_page_label(collective_id, parent_id):
		"""A new page has nothing to name yet, so name where it goes."""
		collective, pages = await collective_and_pages(collective_id)
		return {'parent_page': _find_page(pages, parent_id).get('title'), 'collective': collective.get('name')}

	async def move_page_label(collective_id, page_id, parent_id):
		collective, pages = await collective_and_pages(collective_id)
		page = _find_page(pages, page_id)
		parent = _find_page(pages, parent_id)
		return {'page': page.get('title'), 'collective': collective.get('name'), 'target_page': parent.get('title')}

	async def trashed_page_label(collective_id, page_id):
		"""A trashed page is only listed in the trash."""
		collective, pages = await collective_and_pages(collective_id, trash=True)
		return {'page': _find_page(pages, page_id, 'trashed page').get('title'), 'collective': collective.get('name')}

	async def _page_webdav_url(user_id: str, page: dict) -> str:
		# A page's markdown file lives at:
		#   /remote.php/dav/files/{user}/{collectivePath}/{filePath}/{fileName}
		# filePath is empty for top-level pages.
		parts = [page['collectivePath'], page.get('filePath') or '', page['fileName']]
		segments = '/'.join(p for p in parts if p).split('/')
		encoded = [quote(s, safe='') for s in segments if s]
		return f"{nc.app_cfg.endpoint}/remote.php/dav/files/{user_id}/{'/'.join(encoded)}"

	# --- Collectives ---

	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_collectives():
		"""
		List all Collectives (wiki-like knowledge bases) the current user is a member of.
		Each collective contains pages of Markdown content, organized in a tree.
		:return: list of collectives with id, name, emoji, slug, and the user's permissions (canEdit, canShare)
		"""
		return json.dumps(await nc.ocs('GET', '/ocs/v2.php/apps/collectives/api/v1.0/collectives'))

	@tool
	@new_item_in('collectives')
	@impulse(new_collective_radius)
	# Trashing it again undoes the collective itself.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	async def create_collective(name: str, emoji: Optional[str] = None):
		"""
		Create a new Collective (wiki-like knowledge base) with the current user as its admin.
		This also creates a team (circle) of the same name that holds the collective's members;
		add people, groups or other teams to it with add_member_to_circle using the returned circleId.
		The collective starts with a landing page; add pages with create_page.
		If a team with that name already exists and the current user administers it, the collective
		is created for that existing team and everyone in it gets access; if the user does not
		administer it, creation fails. Check list_circles first and pick another name unless
		reusing the team is intended.
		"""
		payload = {'name': name}
		if emoji:
			payload['emoji'] = emoji
		result = await nc.ocs('POST', '/ocs/v2.php/apps/collectives/api/v1.0/collectives', json=payload)
		collective = result.get('collective', result) if isinstance(result, dict) else {}
		if 'id' in collective:
			await add_created_item(nc, 'collectives', f'collective:{int(collective["id"])}')
		return json.dumps(result)

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@destructive
	# It stays in the Collectives trash until someone restores or deletes it there.
	@reversibility(Reversibility.RECOVERABLE)
	@item_count(collective_page_count)
	@confirmation_display(labels=collective_label)
	async def trash_collective(collective_id: int):
		"""
		Move a Collective to the Collectives trash. Only admins of the collective's team can do this.
		The collective, its pages and its team are kept and it can be restored or deleted
		permanently from the Collectives app.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:return: the trashed collective's metadata
		"""
		return json.dumps(await nc.ocs('DELETE', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}'))

	# --- Pages (read) ---

	@tool
	@scoped(_collective_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_collective_pages(collective_id: int):
		"""
		List all pages in a Collective as a flat list with tree information.
		Pages form a tree via parentId (0 = top-level / landing page). Each page has an id needed
		by every other page tool, a title, and metadata (emoji, tags, last editor, trashed status).
		Markdown content is not included - fetch it with get_page_content.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:return: list of pages with id, title, emoji, parentId, subpageOrder, tags, lastUserId, timestamp, size, trashTimestamp
		"""
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages'))

	@tool
	@scoped(_collective_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_page(collective_id: int, page_id: int):
		"""
		Get metadata for a single Collectives page (without the markdown body).
		Use get_page_content for the markdown body.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:return: page metadata including title, emoji, parentId, subpageOrder, tags, lastUserId, timestamp, size
		"""
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}'))

	@tool
	@scoped(_collective_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_page_content(collective_id: int, page_id: int):
		"""
		Get the Markdown content of a Collectives page.
		Fetches the underlying .md file via WebDAV. Returns an empty string for pages that have
		never been written to (newly created pages materialize their file on first write).
		Pages last written by update_page_content end with its AI-authored note; that note is
		part of the returned content and is replaced, not duplicated, on the next write.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:return: the markdown content of the page, or empty string if the file has not been written yet
		"""
		page_resp = await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}')
		page = page_resp['page'] if isinstance(page_resp, dict) and 'page' in page_resp else page_resp
		user_id = await nc.user
		url = await _page_webdav_url(user_id, page)
		response = await nc_dav_request(nc, 'GET', url, headers={
			'Accept': 'text/markdown',
		})
		if response.status_code == 404:
			return ''
		response.raise_for_status()
		return response.text

	@tool
	@scoped(_collective_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_page_trash(collective_id: int):
		"""
		List trashed pages in a Collective. Trashed pages can be restored with restore_page or
		removed permanently with delete_page_permanently. Trashed pages are eventually removed by
		a background job after an admin-configured retention period.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:return: list of trashed pages with id, title, trashTimestamp, parentId, and the rest of the page metadata
		"""
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/trash'))

	# --- Pages (write) ---

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=parent_page_label, highlight=('title',))
	async def create_page(collective_id: int, parent_id: int, title: str):
		"""
		Create a new page in a Collective as a child of an existing page.
		Use parent_id = landing page id (from list_collective_pages, the page with parentId=0) for
		a top-level page. The page is created with an empty body; call update_page_content afterward
		to write markdown.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param parent_id: the id of the parent page (obtainable with list_collective_pages)
		:param title: the title for the new page
		:return: the created page's metadata including its id
		"""
		return json.dumps(await nc.ocs('POST', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{parent_id}', json={
			'title': title,
		}))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@reversibility(Reversibility.RECOVERABLE)
	@item_count(1)
	@confirmation_display(labels=page_label)
	async def update_page_content(collective_id: int, page_id: int, content: str):
		"""
		Overwrite the Markdown content of a Collectives page.
		Replaces the entire page body. Always read it with get_page_content right before writing, base
		your change on that content and make sure it is what you expect. To append, concatenate to it.
		If another user has the page open in the real-time editor, their session may overwrite this
		write on save - consider rename_page or trash_page for destructive intent instead.
		A note saying the page was edited with the help of the AI Assistant is appended
		automatically - do not write one yourself, and leave any existing one in the content
		you pass; it is replaced rather than duplicated.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:param content: the new markdown body for the page (replaces existing content)
		:return: success confirmation with the page id
		"""
		page_resp = await nc.ocs('GET', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}')
		page = page_resp['page'] if isinstance(page_resp, dict) and 'page' in page_resp else page_resp
		user_id = await nc.user
		url = await _page_webdav_url(user_id, page)
		body = _strip_ai_disclaimer(content).rstrip()
		stamped = f"{body}\n\n{_AI_DISCLAIMER}\n" if body else f"{_AI_DISCLAIMER}\n"
		response = await nc_dav_request(nc, 'PUT', url, headers={
			'Content-Type': 'text/markdown',
		}, data=stamped)
		response.raise_for_status()
		return json.dumps({'status': 'success', 'page_id': page_id})

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	# The title it replaces is not kept anywhere.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=page_label, highlight=('title',))
	async def rename_page(collective_id: int, page_id: int, title: str):
		"""
		Change the title of a Collectives page. Also renames the underlying .md file on disk.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:param title: the new title
		:return: the updated page metadata
		"""
		return json.dumps(await nc.ocs('PUT', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}', json={
			'title': title,
		}))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=move_page_label)
	async def move_page(collective_id: int, page_id: int, parent_id: int):
		"""
		Move a page under a different parent within the same collective.
		Use parent_id = landing page id to move the page to top-level.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page to move (obtainable with list_collective_pages)
		:param parent_id: the id of the new parent page (obtainable with list_collective_pages)
		:return: the updated page metadata
		"""
		return json.dumps(await nc.ocs('PUT', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}', json={
			'parentId': parent_id,
		}))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	# The emoji it replaces is not kept anywhere.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=page_label)
	async def set_page_emoji(collective_id: int, page_id: int, emoji: str):
		"""
		Set or clear the emoji icon for a Collectives page.
		The emoji is displayed in the page tree and title bar. Pass an empty string to clear.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:param emoji: a single emoji character (e.g. "📝"), or empty string to clear
		:return: the updated page metadata
		"""
		return json.dumps(await nc.ocs('PUT', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}/emoji', json={
			'emoji': emoji,
		}))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@destructive
	@reversibility(Reversibility.RECOVERABLE)
	@item_count(page_subtree_size)
	@confirmation_display(labels=page_label)
	async def trash_page(collective_id: int, page_id: int):
		"""
		Soft-delete a page by moving it to the collective's page trash.
		Trashed pages can be restored with restore_page until a background job purges them after
		the admin-configured retention period. Use delete_page_permanently on a trashed page to
		remove it immediately.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the page (obtainable with list_collective_pages)
		:return: the trashed page metadata with trashTimestamp set
		"""
		return json.dumps(await nc.ocs('DELETE', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/{page_id}'))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(trashed_subtree_size)
	@confirmation_display(labels=trashed_page_label)
	async def restore_page(collective_id: int, page_id: int):
		"""
		Restore a previously trashed page back to the collective.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the trashed page (obtainable with list_page_trash)
		:return: the restored page metadata with trashTimestamp cleared
		"""
		return json.dumps(await nc.ocs('PATCH', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/trash/{page_id}'))

	@tool
	@scoped(_collective_scope)
	@impulse(collective_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(trashed_subtree_size)
	@confirmation_display(labels=trashed_page_label)
	async def delete_page_permanently(collective_id: int, page_id: int):
		"""
		Permanently delete a page that is already in the trash. This cannot be undone.
		To delete a live page, call trash_page first, then this tool.
		:param collective_id: the id of the collective (obtainable with list_collectives)
		:param page_id: the id of the trashed page (obtainable with list_page_trash)
		:return: confirmation of permanent deletion
		"""
		return json.dumps(await nc.ocs('DELETE', f'/ocs/v2.php/apps/collectives/api/v1.0/collectives/{collective_id}/pages/trash/{page_id}'))

	return [
		list_collectives,
		create_collective,
		trash_collective,
		list_collective_pages,
		get_page,
		get_page_content,
		list_page_trash,
		create_page,
		update_page_content,
		rename_page,
		move_page,
		set_page_emoji,
		trash_page,
		restore_page,
		delete_page_permanently,
	]


def get_category_name():
	return "Collectives"


async def is_available(nc: AsyncNextcloudApp):
	try:
		await nc.ocs('GET', '/ocs/v2.php/apps/collectives/api/v1.0/collectives')
	except Exception:
		return False
	return True
