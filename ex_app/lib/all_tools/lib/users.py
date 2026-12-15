# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
from nc_py_api import AsyncNextcloudApp


async def display_name(nc: AsyncNextcloudApp, user_id) -> str:
	"""Another user's display name as the current user may see it, or their account id.

	The user API only answers admins and subadmins about other accounts; the
	autocomplete the share dialogs use answers everyone, within the instance's
	user listing settings, so a user hidden from the current one stays an id.
	"""
	user_id = str(user_id)
	try:
		results = await nc.ocs('GET', '/ocs/v2.php/core/autocomplete/get', params={
			'search': user_id,
			'shareTypes[]': 0,
			'limit': 10,
		})
	except Exception:  # noqa: BLE001 - the account id still names them
		return user_id
	match = next((r for r in results or [] if r.get('id') == user_id), None)
	return (match or {}).get('label') or user_id
