# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tells users what MCP clients did on their behalf.

The chat asks the user before a call that reaches one of the admin's confirmation
thresholds. For calls of an MCP client that is up to the client, so the user gets a
notification about each of them instead.
"""
from dataclasses import dataclass

from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.impulse import (
	clean_label,
	classify_call,
	describe_tool_call,
	static_classification,
)
from ex_app.lib.logger import logger
from ex_app.lib.tools import get_confirmation_policy


def _(text: str) -> str:
	"""Marks a text for translation; AppAPI translates it for the user who gets it."""
	return text


SUBJECT = _("A connected app used the tool {tool}")
MESSAGE = _("Affected: {items}. Nextcloud did not ask you to confirm this. If you do not recognize it, revoke the access of the app in your security settings.")
MESSAGE_WITHOUT_ITEMS = _("Nextcloud did not ask you to confirm this. If you do not recognize it, revoke the access of the app in your security settings.")

SECURITY_SETTINGS_PATH = "index.php/settings/user/security"


@dataclass(frozen=True)
class Notice:
	tool_name: str
	items: str


async def prepare_notice(nc: AsyncNextcloudApp, tool, tool_args: dict) -> Notice | None:
	"""What to tell the user about a call once it went through, or None if the chat would not ask about it.

	Reads are left out even if the admin has the chat confirm them: a client makes
	many of them, and the notices that matter would drown.
	"""
	try:
		if static_classification(tool).read_only:
			return None
		policy = await get_confirmation_policy(nc)
		if not policy.needs_confirmation([await classify_call(tool, tool_args, policy.count_limit)]):
			return None
		return Notice(tool.name, await _describe_items(tool, tool_args))
	except Exception as e:  # noqa: BLE001 - a notice must never break a tool call
		logger.warning(f"Could not work out whether to notify about '{tool.name}', notifying: {type(e).__name__}")
		return Notice(tool.name, "")


async def _describe_items(tool, tool_args: dict) -> str:
	"""The items a call touches: the labels the chat would show, or else its first text argument."""
	labels = await describe_tool_call(tool, tool_args)
	if labels:
		return ", ".join(", ".join(value) if isinstance(value, list) else value for value in labels.values())
	return next((clean_label(value) for value in tool_args.values() if isinstance(value, str) and value), "")


async def send_notice(nc: AsyncNextcloudApp, notice: Notice) -> None:
	params = {"tool": _highlight("tool", notice.tool_name)}
	message, message_params = MESSAGE_WITHOUT_ITEMS, None
	if notice.items:
		message, message_params = MESSAGE, {"items": _highlight("items", notice.items)}
	try:
		# Absolute, so that it also opens from the mobile and desktop clients
		link = (await nc.ocs(
			"GET", "/ocs/v2.php/apps/app_api/api/v1/info/nextcloud_url/absolute", json={"url": SECURITY_SETTINGS_PATH},
		))["absolute_url"]
		await nc.notifications.create(SUBJECT, message, params, message_params, link=link)
	except Exception as e:  # noqa: BLE001 - the call went through, its result must reach the client
		logger.warning(f"Could not notify the user about '{notice.tool_name}': {type(e).__name__}")


def _highlight(key: str, name: str) -> dict:
	return {"type": "highlight", "id": key, "name": name}
