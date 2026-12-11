# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""send_email and create_email_draft: CC and BCC recipients and their item count.

Run standalone:

	PYTHONPATH=. python tests/test_mail_cc_bcc.py

or via pytest when available. The network layer is stubbed with a fake.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import mail  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import classify_item_count  # noqa: E402


class _FakeResponse:
	def raise_for_status(self):
		pass

	def json(self):
		return {'status': 'success', 'data': {}}


class _FakeAsyncNc:
	"""Records the OCS and plain requests the mail tools send."""

	def __init__(self):
		self.requests = []
		self.app_cfg = SimpleNamespace(endpoint='http://nextcloud')
		self._session = SimpleNamespace(adapter=SimpleNamespace(request=self._request))

	async def ocs(self, method, path, json=None, **kwargs):
		self.requests.append({'method': method, 'path': path, 'json': json})
		return {}

	async def _request(self, method, url, json=None, **kwargs):
		self.requests.append({'method': method, 'path': url, 'json': json})
		return _FakeResponse()


def _tool(nc, name):
	return next(t for t in asyncio.run(mail.get_tools(nc)) if t.name == name)


ARGS = {'subject': 's', 'body': 'b', 'account_id': 1, 'to_emails': ['to@example.com']}
CC_BCC = {'cc_emails': ['cc@example.com'], 'bcc_emails': ['bcc1@example.com', 'bcc2@example.com']}


def _emails(recipients):
	return [r['email'] for r in recipients]


def test_send_email_passes_cc_and_bcc():
	nc = _FakeAsyncNc()
	asyncio.run(_tool(nc, 'send_email').ainvoke({**ARGS, 'from_email': 'me@example.com', **CC_BCC}))
	payload = nc.requests[0]['json']
	assert _emails(payload['cc']) == ['cc@example.com'], payload
	assert _emails(payload['bcc']) == ['bcc1@example.com', 'bcc2@example.com'], payload


def test_send_email_without_cc_and_bcc_sends_empty_lists():
	nc = _FakeAsyncNc()
	asyncio.run(_tool(nc, 'send_email').ainvoke({**ARGS, 'from_email': 'me@example.com'}))
	payload = nc.requests[0]['json']
	assert payload['cc'] == [] and payload['bcc'] == [], payload


def test_create_email_draft_passes_cc_and_bcc():
	nc = _FakeAsyncNc()
	asyncio.run(_tool(nc, 'create_email_draft').ainvoke({**ARGS, **CC_BCC}))
	payload = nc.requests[0]['json']
	assert nc.requests[0]['path'].endswith('/index.php/apps/mail/api/drafts'), nc.requests[0]
	assert _emails(payload['cc']) == ['cc@example.com'], payload
	assert _emails(payload['bcc']) == ['bcc1@example.com', 'bcc2@example.com'], payload


def test_send_email_counts_cc_and_bcc_recipients():
	tool = _tool(_FakeAsyncNc(), 'send_email')
	count = asyncio.run(classify_item_count(tool, {**ARGS, 'from_email': 'me@example.com', **CC_BCC}, 100))
	assert count == 4, count


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
