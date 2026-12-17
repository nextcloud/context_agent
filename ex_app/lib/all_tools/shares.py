# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
from typing import Optional
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.audience import share_id_radius
from ex_app.lib.all_tools.lib.files import count_share_tree, count_shared_tree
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
from ex_app.lib.all_tools.lib.scope import file_id_item, file_path_item, scoped, unscoped


def _path_scope(path):
	return file_path_item(path)


def _list_shares_scope(path=None):
	# without a path the shares of all the user's files are listed
	return file_path_item(path) if path else ('files', None)


async def get_tools(nc: AsyncNextcloudApp):

	async def existing_share_radius(share_id):
		"""Look the share up to see who it already grants access to."""
		return await share_id_radius(nc, share_id)

	async def path_tree_count(path=None, count_limit=None):
		"""Sharing a folder exposes everything in it."""
		return await count_shared_tree(nc, path, count_limit)

	async def existing_share_count(share_id=None, count_limit=None):
		"""Everything the share already exposes, folder contents included."""
		return await count_share_tree(nc, share_id, count_limit)

	async def get_share(share_id):
		"""The share under this id; some servers answer with it wrapped in a list."""
		share = await nc.ocs('GET', f'/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}')
		if isinstance(share, list):
			share = share[0] if share else {}
		return share

	async def share_scope(share_id):
		"""A share is in scope with the file or folder it shares"""
		return file_id_item((await get_share(share_id))['file_source'])

	async def share_deletion_reversibility(share_id):
		"""A share with a user, group, team or Talk conversation can be made again just
		like it was. A link or mail share cannot: a new one gets a new token, and the
		old link stays dead."""
		share = await get_share(share_id)
		try:
			share_type = int(share.get('share_type'))
		except (TypeError, ValueError):
			return Reversibility.IRREVERSIBLE
		# 0 = user, 1 = group, 7 = team (circle), 10 = Talk conversation
		if share_type in (0, 1, 7, 10):
			return Reversibility.REVERSIBLE
		return Reversibility.IRREVERSIBLE

	async def share_label(share_id):
		"""Name the share by the file and recipient Nextcloud holds under the id."""
		share = await get_share(share_id)
		path = share.get('path') or share.get('file_target')
		if not path:
			raise ValueError(f'No share {share_id}')
		# 3 = public link, which has no recipient to name
		if str(share.get('share_type')) == '3':
			return {'public_link': path}
		return {'file': path, 'shared_with': share.get('share_with_displayname') or share.get('share_with')}

	@tool
	@scoped(_list_shares_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_shares(path: Optional[str] = None, shared_with_me: bool = False):
		"""
		List all shares or shares for a specific file/folder
		:param path: optional path to list shares for a specific file/folder
		:param shared_with_me: if True, lists shares that others have shared with the current user
		:return: list of shares with details about permissions and share type
		"""
		params = {}
		if path:
			params['path'] = path
		if shared_with_me:
			params['shared_with_me'] = 'true'

		return await nc.ocs('GET', '/ocs/v2.php/apps/files_sharing/api/v1/shares', params=params)

	@tool
	@scoped(_path_scope)
	@impulse(ImpulseRadius.INDIVIDUALS)
	# Whoever it reaches can read and copy it right away; revoking it later does not take that back.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(path_tree_count)
	async def share_with_user(path: str, share_with: str, permissions: int = 19):
		"""
		Share a file or folder with a user
		:param path: the path of the file or folder to share
		:param share_with: the user id to share with
		:param permissions: permissions bitmask - 1=read, 2=update, 4=create, 8=delete, 16=share. Default is 19 (read+update+delete+share)
		:return: the created share
		"""
		return await nc.ocs('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares', json={
			'path': path,
			'shareType': 0,  # 0 = user
			'shareWith': share_with,
			'permissions': permissions
		})

	@tool
	@scoped(_path_scope)
	@impulse(ImpulseRadius.GROUP)
	# Whoever it reaches can read and copy it right away; revoking it later does not take that back.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(path_tree_count)
	async def share_with_group(path: str, share_with: str, permissions: int = 19):
		"""
		Share a file or folder with a group
		:param path: the path of the file or folder to share
		:param share_with: the group name to share with
		:param permissions: permissions bitmask - 1=read, 2=update, 4=create, 8=delete, 16=share. Default is 19 (read+update+delete+share)
		:return: the created share
		"""
		return await nc.ocs('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares', json={
			'path': path,
			'shareType': 1,  # 1 = group
			'shareWith': share_with,
			'permissions': permissions
		})

	@tool
	@scoped(share_scope)
	@impulse(existing_share_radius)
	# Whoever it reaches can edit, delete or reshare right away; lowering them later does not take that back.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(existing_share_count)
	@confirmation_display(labels=share_label)
	async def update_share_permissions(share_id: int, permissions: int):
		"""
		Update permissions for an existing share
		:param share_id: the id of the share to update (obtainable via list_shares)
		:param permissions: new permissions bitmask - 1=read, 2=update, 4=create, 8=delete, 16=share
		:return: the updated share
		"""
		return await nc.ocs('PUT', f'/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}', json={
			'permissions': permissions
		})

	@tool
	@scoped(share_scope)
	@impulse(existing_share_radius)
	@destructive
	@reversibility(share_deletion_reversibility)
	@item_count(existing_share_count)
	@confirmation_display(labels=share_label)
	async def delete_share(share_id: int):
		"""
		Remove/delete a share
		:param share_id: the id of the share to delete (obtainable via list_shares)
		:return: confirmation of deletion
		"""
		return await nc.ocs('DELETE', f'/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}')

	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_user_groups():
		"""
		List all groups the current user belongs to
		:return: list of group names
		"""
		user_info = await nc.ocs('GET', '/ocs/v2.php/cloud/user')
		return user_info.get('groups', [])

	@tool
	@scoped(share_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_share_info(share_id: int):
		"""
		Get detailed information about a specific share
		:param share_id: the id of the share (obtainable via list_shares)
		:return: share details including permissions, expiration, etc.
		"""
		return await nc.ocs('GET', f'/ocs/v2.php/apps/files_sharing/api/v1/shares/{share_id}')

	return [
		list_shares,
		share_with_user,
		share_with_group,
		update_share_permissions,
		delete_share,
		list_user_groups,
		get_share_info
	]

def get_category_name():
	return "Sharing and Groups"

async def is_available(nc: AsyncNextcloudApp):
	return True
