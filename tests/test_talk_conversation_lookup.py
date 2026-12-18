# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Finding a Talk conversation by the name or token the model passes.

Run standalone:

	PYTHONPATH=. python tests/test_talk_conversation_lookup.py

or via pytest when available.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api.talk import Conversation, ConversationType  # noqa: E402

from ex_app.lib.all_tools.talk import find_conversation  # noqa: E402


def _conversation(name, token):
	return Conversation({
		'displayName': name,
		'token': token,
		'type': ConversationType.GROUP,
		'unreadMessages': 0,
		'lastActivity': 0,
	})


SUPPORT = _conversation('\U0001F6E0\uFE0F Support', 'sup123')
DEV_TEAM = _conversation('\U0001F469\u200D\U0001F4BB Dev Team', 'dev123')
STANDUP = _conversation('Standup', 'std123')
CONVERSATIONS = [SUPPORT, DEV_TEAM, STANDUP]


def _expect_error(name):
	try:
		find_conversation(CONVERSATIONS, name)
	except ValueError as e:
		return str(e)
	raise AssertionError(f'expected no conversation for "{name}"')


def test_exact_name():
	assert find_conversation(CONVERSATIONS, '\U0001F6E0\uFE0F Support') is SUPPORT
	assert find_conversation(CONVERSATIONS, 'Standup') is STANDUP


def test_token():
	assert find_conversation(CONVERSATIONS, 'dev123') is DEV_TEAM


def test_emoji_encoded_differently():
	# without the variation selector, and without the zero-width joiner
	assert find_conversation(CONVERSATIONS, '\U0001F6E0 Support') is SUPPORT
	assert find_conversation(CONVERSATIONS, '\U0001F469\U0001F4BB Dev Team') is DEV_TEAM


def test_unknown_name():
	assert 'list_talk_conversations' in _expect_error('Marketing')


if __name__ == "__main__":
	failed = 0
	for name, fn in list(globals().items()):
		if name.startswith("test_") and callable(fn):
			try:
				fn()
				print(f"PASS {name}")
			except Exception as exc:
				failed += 1
				print(f"FAIL {name}: {type(exc).__name__}: {exc}")
	sys.exit(1 if failed else 0)
