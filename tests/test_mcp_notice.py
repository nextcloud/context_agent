# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The notifications users get about what MCP clients did.

Runnable standalone (``python tests/test_mcp_notice.py``) or via pytest.
No network: the tools run on a local FastMCP server with a stand-in for Nextcloud.
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastmcp import Client, FastMCP  # noqa: E402
from fastmcp.server.middleware import Middleware  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from ex_app.lib import mcp_notice, mcp_server  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	ConfirmationPolicy,
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	destructive,
	impulse,
	item_count,
	read_only,
	reversibility,
)

notes = {}


@tool
@impulse(ImpulseRadius.EXTERNAL)
@reversibility(Reversibility.IRREVERSIBLE)
@item_count(1)
async def publish_note(path: str):
	"""Publish a note."""
	return 'published'


@tool
@impulse(ImpulseRadius.EXTERNAL)
@reversibility(Reversibility.IRREVERSIBLE)
@item_count(1)
async def fail_to_publish(path: str):
	"""Fail."""
	raise RuntimeError('no')


@tool
@impulse(ImpulseRadius.SELF)
@read_only
async def read_note(path: str):
	"""Read a note."""
	return 'content'


@tool
@impulse(ImpulseRadius.SELF)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def star_note(path: str):
	"""Star a note."""
	return 'starred'


@tool
@impulse(ImpulseRadius.SELF)
@destructive
@reversibility(Reversibility.IRREVERSIBLE)
@item_count(1)
@confirmation_display(labels=lambda note_id: {'file': notes[note_id]})
async def delete_note(note_id: str):
	"""Delete a note."""
	return notes.pop(note_id)


TOOLS = [publish_note, fail_to_publish, read_note, star_note, delete_note]


def call(name, args, policy=None, policy_error=None, notify_error=None):
	"""Call a tool the way an MCP client does; returns the result and the notifications sent."""
	nc = MagicMock()
	nc.ocs = AsyncMock(return_value={'absolute_url': 'https://cloud.example/security'})
	nc.notifications.create = AsyncMock(side_effect=notify_error)

	class SetClient(Middleware):
		async def on_message(self, context, call_next):
			context.fastmcp_context.set_state('nextcloud', nc)
			return await call_next(context)

	async def run():
		mcp = FastMCP(name='test')
		mcp.add_middleware(SetClient())
		for t in TOOLS:
			mcp_server.register_tool(mcp, t)
		async with Client(mcp) as client:
			return await client.call_tool(name, args, raise_on_error=False)

	get_policy = AsyncMock(return_value=policy or ConfirmationPolicy(), side_effect=policy_error)
	with patch.object(mcp_server, 'get_exposed_tools', AsyncMock(return_value=TOOLS)), \
			patch.object(mcp_notice, 'get_confirmation_policy', get_policy):
		result = asyncio.run(run())
	return result, nc.notifications.create.await_args_list


def test_call_the_chat_would_ask_about_is_notified():
	result, sent = call('publish_note', {'path': '/a.md'})
	assert result.content[0].text == 'published'
	assert len(sent) == 1
	subject, message, subject_params, message_params = sent[0].args
	assert subject_params['tool']['name'] == 'publish_note'
	assert message_params['items']['name'] == '/a.md'
	assert '{tool}' in subject and '{items}' in message
	assert sent[0].kwargs['link'] == 'https://cloud.example/security'


def test_call_the_chat_would_not_ask_about_is_not_notified():
	assert call('star_note', {'path': '/a.md'})[1] == []


def test_thresholds_of_the_admin_apply():
	strict = ConfirmationPolicy(impulse_threshold=ImpulseRadius.SELF)
	assert len(call('star_note', {'path': '/a.md'}, policy=strict)[1]) == 1


def test_reads_are_never_notified():
	strict = ConfirmationPolicy(impulse_threshold=ImpulseRadius.SELF)
	assert call('read_note', {'path': '/a.md'}, policy=strict)[1] == []


def test_failed_call_is_not_notified():
	result, sent = call('fail_to_publish', {'path': '/a.md'})
	assert result.is_error
	assert sent == []


def test_items_are_looked_up_before_the_call():
	notes['7'] = 'Holiday plans'
	result, sent = call('delete_note', {'note_id': '7'})
	assert result.content[0].text == 'Holiday plans'
	assert sent[0].args[3]['items']['name'] == 'Holiday plans'


def test_unknown_policy_is_notified_and_does_not_break_the_call():
	result, sent = call('star_note', {'path': '/a.md'}, policy_error=RuntimeError('down'))
	assert result.content[0].text == 'starred'
	assert len(sent) == 1
	assert '{items}' not in sent[0].args[1]


def test_failed_notification_does_not_break_the_call():
	result, sent = call('publish_note', {'path': '/a.md'}, notify_error=RuntimeError('no notifications app'))
	assert result.content[0].text == 'published'
	assert len(sent) == 1


if __name__ == '__main__':
	for name, test in list(globals().items()):
		if name.startswith('test_'):
			test()
			print(f'{name}: ok')
