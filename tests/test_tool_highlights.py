# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which arguments each tool highlights when its calls are confirmed.

The confirmation card shows these next to the labels; a highlight dropped by
accident takes, say, the body of an email off the card again, so every one is
pinned here. A tool that highlights nothing is left out of the list.

Run standalone (``python tests/test_tool_highlights.py``) or via pytest.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools.lib.impulse import highlighted_arguments  # noqa: E402
from tests.test_tool_classification_markers import _build_all_tools  # noqa: E402

HIGHLIGHTS = {
	'send_email': ['subject', 'body'],
	'add_card': ['title', 'description', 'due_date', 'start_date'],
	'update_card': ['title', 'description', 'due_date', 'start_date'],
	'create_stack': ['title'],
	'rename_stack': ['title'],
	'add_card_comment': ['message'],
	'update_card_comment': ['message'],
	'send_message_to_conversation': ['message'],
	'reply_to_message': ['message'],
	'add_reaction': ['reaction'],
	'create_poll': ['question', 'options'],
	'share_file_to_conversation': ['caption'],
	'create_page': ['title'],
	'rename_page': ['title'],
	'create_scheduled_task': ['title', 'prompt'],
	'update_scheduled_task': ['title', 'prompt'],
	'create_work_package': ['title', 'description'],
	'schedule_event': ['title', 'start_date', 'start_time', 'recurrence_rule', 'attendees'],
	'update_circle': ['name'],
	'update_task': ['title', 'description', 'due_date', 'due_time'],
}


def _highlights():
	"""What each tool highlights when a call sets every one of its arguments."""
	found = {}
	for tools in _build_all_tools().values():
		for tool in tools:
			every_argument = {name: 'x' for name in (tool.args or {})}
			names = highlighted_arguments(tool, every_argument)
			if names:
				found[tool.name] = names
	return found


def test_every_highlight_is_pinned():
	assert _highlights() == HIGHLIGHTS


if __name__ == '__main__':
	test_every_highlight_is_pinned()
	print('ok test_every_highlight_is_pinned')
