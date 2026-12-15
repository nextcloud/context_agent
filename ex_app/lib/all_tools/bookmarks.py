# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import json
from typing import Optional
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.audience import share_type_radius
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, confirmation_display, destructive, impulse, item_count, read_only, reversibility
from ex_app.lib.all_tools.lib.session import nc_request


async def get_tools(nc: AsyncNextcloudApp):

	BOOKMARKS_API = f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks"
	BOOKMARKS_HEADERS = {"Content-Type": "application/json", "OCS-APIREQUEST": "true"}

	async def bookmarks_get(path):
		response = await nc_request(nc, 'GET', f"{BOOKMARKS_API}{path}", headers=BOOKMARKS_HEADERS)
		payload = response.json()
		if payload.get('status') != 'success':
			raise ValueError(f'Bookmarks API said {payload.get("status")!r} for {path}')
		return payload

	async def folder_radius(folder_id=None, parent_folder_id=None):
		"""Who a bookmark folder is shared with. The root folder cannot be shared."""
		folder_id = folder_id if folder_id is not None else parent_folder_id
		if folder_id is None or int(folder_id) < 0:
			return ImpulseRadius.SELF
		radius = ImpulseRadius.SELF
		for share in (await bookmarks_get(f'/folder/{int(folder_id)}/shares')).get('data') or []:
			# Bookmarks stores the Nextcloud share type: user, group or team.
			radius = max(radius, share_type_radius(share.get('type')))
		return radius

	async def bookmark_radius(bookmark_id, folders=None):
		"""A bookmark reaches whoever its folders are shared with, before and after a move."""
		item = (await bookmarks_get(f'/bookmark/{int(bookmark_id)}')).get('item') or {}
		current = item.get('folders')
		if current is None:
			raise ValueError(f'Could not read the folders of bookmark {bookmark_id!r}')
		radius = ImpulseRadius.SELF
		for folder in list(current) + list(folders or []):
			radius = max(radius, await folder_radius(folder))
		return radius

	async def bookmark_label(bookmark_id):
		"""Name the bookmark by what Bookmarks holds under this id, not by what the model says it is."""
		item = (await bookmarks_get(f'/bookmark/{int(bookmark_id)}')).get('item') or {}
		# Bookmarks leaves the title empty when it could not fetch one from the page.
		name = item.get('title') or item.get('url')
		if not name:
			raise ValueError(f'Could not read bookmark {bookmark_id!r}')
		return {'bookmark': name}

	async def folder_title(folder_id):
		item = (await bookmarks_get(f'/folder/{int(folder_id)}')).get('item') or {}
		if not item.get('title'):
			raise ValueError(f'Could not read the title of folder {folder_id!r}')
		return item['title']

	async def folder_label(folder_id=None, parent_folder_id=None):
		"""Name the folder a new item goes into. The root folder needs no naming."""
		folder_id = folder_id if folder_id is not None else parent_folder_id
		if folder_id is None or int(folder_id) < 0:
			return None
		return {'folder': await folder_title(folder_id)}

	async def bookmark_update_label(bookmark_id, folders=None):
		"""Name the bookmark, and the folders it is put in when the call moves it: those are ids too."""
		if not folders:
			return await bookmark_label(bookmark_id)
		# Hooks see the arguments before they are validated, so one folder can come as a bare id.
		folders = folders if isinstance(folders, list) else [folders]
		label, *titles = await asyncio.gather(
			bookmark_label(bookmark_id),
			*(folder_title(folder) for folder in folders if int(folder) >= 0),
		)
		# The root folder has no title; '/' is how the user sees it in Bookmarks.
		names = (['/'] if any(int(folder) < 0 for folder in folders) else []) + titles
		return {**label, 'target_folders': names}

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_bookmarks(page: int = 0, limit: int = 100, folder_id: Optional[int] = None, tags: Optional[list[str]] = None):
		"""
		List bookmarks with optional filtering
		:param page: page number for pagination (starts at 0)
		:param limit: number of bookmarks per page (default 100)
		:param folder_id: filter by folder id (obtainable via list_bookmark_folders)
		:param tags: filter by tags - list of tag names
		:return: list of bookmarks with url, title, description, and tags
		"""
		params = {
			'page': page,
			'limit': limit
		}
		if folder_id is not None:
			params['folder'] = folder_id
		if tags:
			params['tags[]'] = tags

		response = await nc_request(nc, 'GET', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/bookmark", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		}, params=params)
		return json.dumps(response.json())

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def search_bookmarks(search_term: str):
		"""
		Search for bookmarks by keyword
		:param search_term: text to search for in bookmark titles, urls, and descriptions
		:return: list of matching bookmarks
		"""
		response = await nc_request(nc, 'GET', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/bookmark", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		}, params={'search': search_term})
		return json.dumps(response.json())

	@tool
	@impulse(folder_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=folder_label)
	async def create_bookmark(url: str, title: Optional[str] = None, description: Optional[str] = None, tags: Optional[list[str]] = None, folder_id: Optional[int] = None):
		"""
		Create a new bookmark
		:param url: the URL to bookmark
		:param title: title for the bookmark (auto-detected if not provided)
		:param description: optional description
		:param tags: list of tags to add to the bookmark
		:param folder_id: folder to place the bookmark in (obtainable via list_bookmark_folders)
		:return: the created bookmark
		"""
		description_with_ai_note = f"{description or ''}\n\nBookmarked by Nextcloud AI Assistant."

		payload = {
			'url': url,
			'description': description_with_ai_note
		}
		if title:
			payload['title'] = title
		if tags:
			payload['tags'] = tags
		if folder_id is not None:
			payload['folders'] = [folder_id]

		response = await nc_request(nc, 'POST', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/bookmark", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		}, json=payload)
		return json.dumps(response.json())

	@tool
	@impulse(bookmark_radius)
	# The description, tags and folders it replaces are not kept anywhere.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=bookmark_update_label)
	async def update_bookmark(bookmark_id: int, url: Optional[str] = None, title: Optional[str] = None, description: Optional[str] = None, tags: Optional[list[str]] = None, folders: Optional[list[int]] = None):
		"""
		Update an existing bookmark
		:param bookmark_id: the id of the bookmark to update (obtainable via list_bookmarks)
		:param url: new URL
		:param title: new title
		:param description: new description
		:param tags: new list of tags (replaces existing tags)
		:param folders: new list of folders (replaces existing folders)
		:return: the updated bookmark
		"""
		payload = {}
		if url is not None:
			payload['url'] = url
		if title is not None:
			payload['title'] = title
		if description is not None:
			payload['description'] = description
		if tags is not None:
			payload['tags'] = tags
		if folders is not None:
			payload['folders'] = folders

		response = await nc_request(nc, 'PUT', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/bookmark/{bookmark_id}", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		}, json=payload)
		return json.dumps(response.json())

	@tool
	@impulse(bookmark_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=bookmark_label)
	async def delete_bookmark(bookmark_id: int):
		"""
		Delete a bookmark
		:param bookmark_id: the id of the bookmark to delete (obtainable via list_bookmarks)
		:return: confirmation of deletion
		"""
		response = await nc_request(nc, 'DELETE', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/bookmark/{bookmark_id}", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		})
		return json.dumps(response.json())

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_bookmark_folders():
		"""
		List all bookmark folders
		:return: list of folders with their id, title, and parent folder
		"""
		response = await nc_request(nc, 'GET', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/folder", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		})
		return json.dumps(response.json())

	@tool
	@impulse(folder_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=folder_label)
	async def create_bookmark_folder(title: str, parent_folder_id: Optional[int] = None):
		"""
		Create a new bookmark folder
		:param title: name for the folder
		:param parent_folder_id: optional parent folder id to create a subfolder (obtainable via list_bookmark_folders)
		:return: the created folder
		"""
		payload = {
			'title': title
		}
		if parent_folder_id is not None:
			payload['parent_folder'] = parent_folder_id

		response = await nc_request(nc, 'POST', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/folder", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		}, json=payload)
		return json.dumps(response.json())

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_bookmark_tags():
		"""
		List all bookmark tags with usage counts
		:return: list of tags with the number of bookmarks using each tag
		"""
		response = await nc_request(nc, 'GET', f"{nc.app_cfg.endpoint}/index.php/apps/bookmarks/public/rest/v2/tag", headers={
			"Content-Type": "application/json",
			"OCS-APIREQUEST": "true",
		})
		return json.dumps(response.json())

	return [
		list_bookmarks,
		search_bookmarks,
		create_bookmark,
		update_bookmark,
		delete_bookmark,
		list_bookmark_folders,
		create_bookmark_folder,
		list_bookmark_tags
	]

def get_category_name():
	return "Bookmarks"

async def is_available(nc: AsyncNextcloudApp):
	return 'bookmarks' in await nc.capabilities