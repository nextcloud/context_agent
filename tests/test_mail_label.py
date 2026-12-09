# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of send_email: the sender as Mail knows the account.

Run standalone:

	PYTHONPATH=. python tests/test_mail_label.py

or via pytest when available. The OCS layer is stubbed with a fake.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import mail  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

ACCOUNTS = [
	{'id': 1, 'email': 'alice@example.com', 'aliases': [{'id': 3, 'email': 'support@example.com', 'name': 'Support'}]},
	{'id': 2, 'email': 'alice@private.test', 'aliases': []},
]


class _FakeAsyncNc:
	def __init__(self):
		self.requests = []

	async def ocs(self, method, path, json=None, **kwargs):
		self.requests.append((method, path))
		if path == '/ocs/v2.php/apps/mail/account/list':
			return ACCOUNTS
		raise AssertionError(f'unexpected OCS call {method} {path}')


def _label(**args):
	nc = _FakeAsyncNc()
	tools = {t.name: t for t in asyncio.run(mail.get_tools(nc))}
	label = asyncio.run(describe_tool_call(tools['send_email'], {'subject': 'Hi', 'body': 'long text', **args}))
	assert all(method == 'GET' for method, _ in nc.requests), nc.requests
	return label


def test_label_names_the_account_and_the_recipients():
	label = _label(account_id=1, from_email='alice@example.com', to_emails=['bob@example.com', 'carol@example.com'])
	assert label == {'sender': 'alice@example.com', 'recipients': ['bob@example.com', 'carol@example.com']}, label
	assert list(label) == ['sender', 'recipients'], label


def test_an_alias_of_the_account_is_shown_as_the_sender():
	label = _label(account_id=1, from_email='support@example.com', to_emails=['bob@example.com'])
	assert label == {'sender': 'support@example.com', 'recipients': ['bob@example.com']}, label


def test_a_from_email_the_account_does_not_have_is_not_shown():
	# the model says it sends from the private account, the call uses the work one
	label = _label(account_id=1, from_email='alice@private.test', to_emails=['bob@example.com'])
	assert label == {'sender': 'alice@example.com', 'recipients': ['bob@example.com']}, label


def test_a_single_address_passed_as_a_string_stays_whole():
	label = _label(account_id=1, from_email='alice@example.com', to_emails='bob@example.com')
	assert label == {'sender': 'alice@example.com', 'recipients': ['bob@example.com']}, label


def test_unknown_account_gives_no_label():
	assert _label(account_id=9, from_email='x@example.com', to_emails=['bob@example.com']) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
