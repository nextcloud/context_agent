# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tools that hand the model text with its personal data redacted, by the Text Anonymizer app.

The file tools read the file and redact its text before anything is returned, so the model only
ever sees the redacted text. Each Text Anonymizer task is deleted once it is done, so the original
text it was given does not stay in Nextcloud's task table until the TaskProcessing cleanup.

Reading a file with the plain file tools and redacting it afterwards would protect nothing: the model
would have seen the personal data already.

No language is sent: Text Anonymizer takes the language of the text itself. Versions that cannot detect
it would analyze every text as English and miss personal data in German text, so the tools are only
offered when the redact task type offers automatic detection.
"""
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.files import (
	get_file_contents,
	get_file_id_by_path,
	get_file_id_from_file_url,
	get_file_node,
)
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, impulse, read_only
from ex_app.lib.all_tools.lib.task_processing import run_task

REDACT_TASK_TYPE = 'text_anonymizer:redact_pii'
CONTAINS_TASK_TYPE = 'text_anonymizer:contains_pii'
# The value of the language input with which Text Anonymizer detects the language of the text
LANGUAGE_AUTO = 'auto'
# What the model gets for a file that cannot be read for redaction. It names no other tool: the
# messages of the plain file tools point to tools that return the text unredacted.
UNREADABLE_FILE = (
	'Failed to read the file for redaction: it is a folder, too large, not a text file or document, '
	'or its text cannot be extracted. It must not be read without redaction: do not read or search it '
	'with get_file_content, get_file_content_by_file_link, find_text_in_file or any other tool. '
	'Tell the user that this file cannot be redacted.'
)


async def _task_types(nc: AsyncNextcloudApp) -> dict:
	return (await nc.ocs('GET', '/ocs/v2.php/taskprocessing/tasktypes'))['types']


def _detects_language(task_type: dict) -> bool:
	"""Whether a task type offers automatic language detection, as Text Anonymizer does in versions after 0.2.0."""
	values = (task_type.get('optionalInputShapeEnumValues') or {}).get('language') or []
	return any(isinstance(value, dict) and value.get('value') == LANGUAGE_AUTO for value in values)


async def redact(nc: AsyncNextcloudApp, text: str) -> str:
	"""The text with every piece of personal data replaced by a placeholder naming its type, e.g. <PERSON>."""
	if not text.strip():
		return text
	return (await run_task(nc, REDACT_TASK_TYPE, {'input': text}, delete=True)).output['output']


async def _redacted_file_text(nc: AsyncNextcloudApp, file_id: int) -> str:
	"""The redacted text of a file, or why it could not be read. Its plain text is never returned."""
	try:
		text = await get_file_contents(nc, await get_file_node(nc, file_id))
	except RuntimeError:
		# The reason is left out: it may point to a tool that reads the file unredacted
		return UNREADABLE_FILE
	return await redact(nc, text)


async def get_tools(nc: AsyncNextcloudApp):

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_redacted_file_content(file_path: str) -> str:
		"""
		Get the text of a file of the current user with all personal data redacted: names, e-mail addresses,
		phone numbers, addresses, IBANs and the like are replaced by placeholders such as <PERSON> or <EMAIL_ADDRESS>.
		Use this instead of get_file_content whenever the user or the task asks to work on a file without seeing
		personal data, or to anonymize or redact it. Never read or search the same file with get_file_content or
		find_text_in_file as well, not even when this tool fails.
		For PDF and office documents (docx, doc, odt, rtf) it redacts the text in them.
		:param file_path: the path of the file
		:return: the redacted text of the file
		"""
		return await _redacted_file_text(nc, await get_file_id_by_path(nc, file_path))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_redacted_file_content_by_file_link(file_url: str) -> str:
		"""
		Get the text of a Nextcloud file with all personal data redacted, from the internal link to that file:
		names, e-mail addresses, phone numbers, addresses, IBANs and the like are replaced by placeholders such as
		<PERSON> or <EMAIL_ADDRESS>.
		Use this instead of get_file_content_by_file_link whenever the user or the task asks to work on a file
		without seeing personal data, or to anonymize or redact it. Never read or search the same file without
		redaction as well, e.g. with get_file_content_by_file_link or find_text_in_file, not even when this tool fails.
		:param file_url: an internal Nextcloud file URL, e.g. https://<host>/f/<fileId> or https://<host>/index.php/f/<fileId>
		:return: the redacted text of the file
		"""
		return await _redacted_file_text(nc, get_file_id_from_file_url(file_url))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def redact_personal_data(text: str) -> str:
		"""
		Redact the personal data in a text: names, e-mail addresses, phone numbers, addresses, IBANs and the like
		are replaced by placeholders such as <PERSON> or <EMAIL_ADDRESS>.
		Use it when the user asks for a redacted or anonymized version of a text, for example before sharing it.
		To read a file without its personal data, use get_redacted_file_content instead.
		:param text: the text to redact
		:return: the redacted text
		"""
		return await redact(nc, text)

	tools = [get_redacted_file_content, get_redacted_file_content_by_file_link, redact_personal_data]

	if CONTAINS_TASK_TYPE in await _task_types(nc):
		@tool
		@impulse(ImpulseRadius.SELF)
		@read_only
		async def contains_personal_data(text: str) -> str:
			"""
			Check whether a text holds personal data that can identify a person, such as a name, an e-mail address,
			a phone number or an IBAN. Dates and URLs alone do not count.
			Use it before passing a text on, for example to decide whether it has to be redacted first.
			:param text: the text to check
			:return: "true" if the text holds personal data, else "false"
			"""
			if not text.strip():
				return 'false'
			return (await run_task(nc, CONTAINS_TASK_TYPE, {'input': text}, delete=True)).output['contains_pii']

		tools.append(contains_personal_data)

	return tools


def get_category_name():
	return "Text anonymization"


async def is_available(nc: AsyncNextcloudApp):
	redact_task_type = (await _task_types(nc)).get(REDACT_TASK_TYPE)
	return redact_task_type is not None and _detects_language(redact_task_type)
