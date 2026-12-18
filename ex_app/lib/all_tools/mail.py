# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
from asyncio import sleep
from datetime import datetime
from html.parser import HTMLParser
from typing import Optional

import pytz
from niquests import ConnectionError, Timeout
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp
from nc_py_api.ex_app import LogLvl

from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.scope import scoped, unscoped
from ex_app.lib.all_tools.lib.tz import profile_timezone, since_timestamp, user_timezone_async
from ex_app.lib.logger import log

BLOCK_TAGS = {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'table', 'hr'}
SKIPPED_TAGS = {'style', 'script', 'head', 'title'}
# Mail's OCS listMessages returns at most 100 messages per request
MAIL_PAGE_SIZE = 100


class _HtmlToText(HTMLParser):
	def __init__(self):
		super().__init__()
		self.parts = []
		self.skip_depth = 0

	def handle_starttag(self, tag, attrs):
		if tag in SKIPPED_TAGS:
			self.skip_depth += 1
		elif tag in BLOCK_TAGS:
			self.parts.append('\n')

	def handle_endtag(self, tag):
		if tag in SKIPPED_TAGS:
			self.skip_depth = max(0, self.skip_depth - 1)
		elif tag in BLOCK_TAGS:
			self.parts.append('\n')

	def handle_data(self, data):
		if self.skip_depth == 0:
			self.parts.append(data)


def html_to_text(html: str) -> str:
	parser = _HtmlToText()
	parser.feed(html)
	lines = [' '.join(line.split()) for line in ''.join(parser.parts).splitlines()]
	text = '\n'.join(lines)
	while '\n\n\n' in text:
		text = text.replace('\n\n\n', '\n\n')
	return text.strip()


def _with_received_at(messages: list, tz) -> list:
	"""Add when the mail server received each message, in tz, next to the Unix timestamp Mail sends."""
	for message in messages:
		if message.get('dateInt'):
			message['received_at'] = datetime.fromtimestamp(message['dateInt'], tz).isoformat()
	return messages


def _cut_at_second(messages: list, n_mails: int) -> list:
	"""
	The newest n_mails of messages, cut so that no second is split, as the next call continues before
	the oldest returned second: fewer, or if all of them share one second, every mail of that second.
	messages must hold all mails of the second at the cut.
	"""
	last_second = messages[n_mails - 1]['dateInt']
	if messages[n_mails]['dateInt'] != last_second:
		return messages[:n_mails]
	whole_seconds = [m for m in messages[:n_mails] if m['dateInt'] != last_second]
	return whole_seconds or [m for m in messages if m['dateInt'] == last_second]


async def _list_single_mails(
	nc, folder_id: int, start: int | None, before: int | None, n_mails: int
) -> tuple[list, bool, bool]:
	"""
	The mails of a folder with start <= sent_at < before, newest first, each reply of a thread separately.
	Returns about n_mails of them, see _cut_at_second, whether more were there, and whether mails of the
	oldest second may be missing because more than a page of mails share it.
	"""
	messages = []
	seen = set()
	cursor = before
	# one more than asked for tells whether there are more
	limit = min(n_mails + 1, MAIL_PAGE_SIZE)
	while True:
		params = {'limit': limit, 'view': 'singleton'}
		if start is not None:
			params['filter'] = f'start:{start}'
		if cursor is not None:
			params['cursor'] = cursor
		page = await nc.ocs('GET', f'/ocs/v2.php/apps/mail/ocs/mailboxes/{folder_id}/messages', json=params)
		new = [m for m in page if m.get('databaseId') not in seen]
		seen.update(m.get('databaseId') for m in new)
		messages.extend(new)
		exhausted = len(page) < limit
		# done once there are more than n_mails and all mails of the second at the cut are here
		if len(messages) > n_mails and (exhausted or messages[-1]['dateInt'] < messages[n_mails - 1]['dateInt']):
			kept = _cut_at_second(messages, n_mails)
			return kept, len(kept) < len(messages) or not exhausted, False
		if exhausted:
			return messages, False, False
		if not new:
			# a whole page of mails shares one second, the cursor can't reach the rest of them
			return messages, True, True
		# Mail's cursor is exclusive (sent_at < cursor); +1 also returns the other mails of the oldest second
		cursor = min(m['dateInt'] for m in page) + 1
		limit = MAIL_PAGE_SIZE


async def _list_mails_between(nc, folder_id: int, start: int | None, before: int | None, n_mails: int, tz) -> dict:
	"""list_mails with since or before, see its docstring"""
	n_mails = min(max(n_mails, 1), MAIL_PAGE_SIZE)
	messages, truncated, incomplete = await _list_single_mails(nc, folder_id, start, before, n_mails)
	result = {'mails': _with_received_at(messages, tz), 'truncated': truncated}
	if truncated and messages:
		result['next_before'] = messages[-1].get('received_at')
	if incomplete:
		result['missing'] = (
			f"{MAIL_PAGE_SIZE} or more mails were received at {result['next_before']}; "
			f"Mail lists only {MAIL_PAGE_SIZE} of one second, so others of that second may be missing"
		)
		await log(
			nc, LogLvl.WARNING,
			f"list_mails: {MAIL_PAGE_SIZE} or more mails share one second in folder {folder_id}, some may be missing",
		)
	return result


def account_item(account_id) -> tuple[str, str]:
	return 'mail', f'account:{int(account_id)}'


def _account_scope(account_id):
	return account_item(account_id)


async def get_tools(nc: AsyncNextcloudApp):
	def recipient_count(to_emails=None):
		return len(to_emails or [])

	async def folder_scope(folder_id):
		"""A folder is in scope with the account it belongs to."""
		for account in await nc.ocs('GET', '/ocs/v2.php/apps/mail/account/list') or []:
			mailboxes = await nc.ocs('GET', '/ocs/v2.php/apps/mail/ocs/mailboxes', json={'accountId': account.get('id')})
			if any(mailbox.get('databaseId') == int(folder_id) for mailbox in mailboxes or []):
				return account_item(account.get('id'))
		raise ValueError(f'No mail folder with id {folder_id!r}')

	async def message_scope(message_id):
		"""A message is in scope with the account it was received in."""
		message = await nc.ocs('GET', f'/ocs/v2.php/apps/mail/message/{int(message_id)}')
		return account_item(message['accountId'])

	async def mail_label(account_id, from_email=None, to_emails=None):
		"""Name the sender as Mail knows the account: from_email is only the model's word for it."""
		accounts = await nc.ocs('GET', '/ocs/v2.php/apps/mail/account/list')
		account = next((a for a in accounts or [] if a.get('id') == int(account_id)), None)
		if account is None:
			raise ValueError(f'No mail account with id {account_id!r}')
		addresses = [account.get('email')] + [alias.get('email') for alias in account.get('aliases') or []]
		sender = from_email if from_email in addresses else account.get('email')
		if isinstance(to_emails, str):
			# Hooks see the arguments before they are validated, so one address can come as a bare string.
			to_emails = [to_emails]
		# The recipients are who the mail goes to, not a description of it.
		return {'sender': sender, 'recipients': list(to_emails or [])}

	@tool
	@scoped(_account_scope)
	@impulse(ImpulseRadius.EXTERNAL)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(recipient_count)
	@confirmation_display(labels=mail_label, highlight=('subject', 'body'))
	async def send_email(subject: str, body: str, account_id: int, from_email: str, to_emails: list[str]):
		"""
		Send an email to a list of email addresses
		:param subject: The subject of the email
		:param body: The body of the email
		:param account_id: The id of the account to send from, obtainable via get_mail_account_list
		:param to_emails: The email addresses to send the message to
		"""
		i = 0
		body_with_ai_note = f"{body}\n\n---\n\nThis email was sent by Nextcloud AI Assistant."
		while i < 20:
			try:
				return await nc.ocs('POST', '/ocs/v2.php/apps/mail/message/send', json={
					'accountId': account_id,
					'fromEmail': from_email,
					'subject': subject,
					'body': body_with_ai_note,
					'isHtml': False,
					'to': [{'label': '', 'email': email} for email in to_emails],
				})
			except (
					ConnectionError,
					Timeout
			) as e:
				await log(nc, LogLvl.DEBUG, "Ignored error during task polling")
				i += 1
				await sleep(1)
				continue
		raise Exception("Failed to send email")

	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_mail_account_list():
		"""
		Lists all available email accounts of the current user including their account id
		:return: list of email accounts with their ids and configuration
		"""

		return await nc.ocs('GET', '/ocs/v2.php/apps/mail/account/list')


	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_mail_folder_list(account_id: int):
		"""
		Lists all mail folders for an email account 
		:param account_id: The id of the account to list as integer, obtainable via get_mail_account_list
		"""
		return await nc.ocs('GET', '/ocs/v2.php/apps/mail/ocs/mailboxes', json={'accountId': account_id})


	@tool
	@scoped(folder_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_mails(folder_id: int, n_mails: int = 30, since: Optional[str] = None, before: Optional[str] = None):
		"""
		Lists all messages in a mailbox folder, newest first
		:param folder_id: The id of the folder to list as integer, obtainable via get_mail_folder_list
		:param n_mails: The number of mails to receive (at most 100). Optional, default is 30
		:param since: Optional ISO datetime; only list mails the mail server received after it, each reply of a
			thread separately. Without a UTC offset it is read in the user's timezone.
		:param before: Optional ISO datetime; only list mails the mail server received before it, each reply of a
			thread separately. Pass next_before of a truncated result to get the next, older mails.
		:return: a list of mails/messages, each with received_at: when the mail server received it,
			in the user's timezone. With since or before: {mails: that list, truncated: true if more mails
			match than were returned, next_before: if truncated, the before to pass for the older ones,
			missing: only if Mail could not list all mails received in one second}.
			If the result is too large to be shown in full, call again with a smaller n_mails.
		"""
		tz_name = await user_timezone_async(nc)
		tz = profile_timezone(tz_name) or pytz.utc
		if since or before:
			start = since_timestamp("since", since, tz_name) + 1 if since else None
			end = since_timestamp("before", before, tz_name) if before else None
			return await _list_mails_between(nc, folder_id, start, end, n_mails, tz)
		messages = await nc.ocs(
			'GET', f'/ocs/v2.php/apps/mail/ocs/mailboxes/{folder_id}/messages', json={'limit': n_mails}
		)
		return _with_received_at(messages, tz)


	@tool
	@scoped(message_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_mail(message_id: int):
		"""
		Gets a single email message including its full body text
		:param message_id: The id of the message as integer, this is the databaseId obtainable via list_mails
		:return: the message with sender, recipients, subject, date, body and attachment names
		"""
		message = await nc.ocs('GET', f'/ocs/v2.php/apps/mail/message/{message_id}')
		body = message.get('body') or ''
		if message.get('hasHtmlBody'):
			body = html_to_text(body)
		return {
			'id': message.get('id'),
			'subject': message.get('subject'),
			'from': message.get('from'),
			'to': message.get('to'),
			'cc': message.get('cc'),
			'replyTo': message.get('replyTo'),
			'dateInt': message.get('dateInt'),
			'flags': message.get('flags'),
			'body': body,
			'attachments': [
				{'fileName': a.get('fileName'), 'mime': a.get('mime'), 'size': a.get('size')}
				for a in message.get('attachments') or []
			],
		}


	return [
		send_email,
		get_mail_account_list,
		get_mail_folder_list,
		list_mails,
		get_mail,
	]

def get_category_name():
	return "Mail"

async def is_available(nc: AsyncNextcloudApp):
	try: 
		await nc.ocs('GET', '/ocs/v2.php/apps/mail/account/list')
	except:
		return False
	return True