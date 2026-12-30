# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The text_anonymizer tools: what is scheduled, and that the model never gets the plain text of a file.

Run standalone:

	PYTHONPATH=. python tests/test_text_anonymizer_tools.py

or via pytest when available. The network layer is stubbed: the fake answers the
taskprocessing tasktypes and schedule endpoints and redacts by a fixed lookup. File
lookups are replaced by stubs, because the real ones do WebDAV requests.
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import text_anonymizer  # noqa: E402
from ex_app.lib.all_tools.lib import files as files_lib  # noqa: E402

REDACT = 'text_anonymizer:redact_pii'
CONTAINS = 'text_anonymizer:contains_pii'
PLAIN = 'Call Anna Müller at +49 30 1234567.'
REDACTED = 'Call <PERSON> at <PHONE_NUMBER>.'


class _FakeNextcloudApp:
	"""Records the scheduled tasks; serves immediately successful Text Anonymizer tasks."""

	def __init__(self, tasktypes=(REDACT, CONTAINS), contains='true', languages=('auto', 'en', 'de')):
		# Text Anonymizer after 0.2.0 offers 'auto'; 0.2.0 only 'en' and 'de'
		enum = {'language': [{'name': value, 'value': value} for value in languages]}
		self.tasktypes = {tasktype: {'optionalInputShapeEnumValues': enum} for tasktype in tasktypes}
		self.contains = contains
		self.scheduled = []
		self.deleted = []

	async def log(self, level, content):
		"""Sink for run_task's debug logging."""

	async def ocs(self, method, endpoint, json=None, **_kwargs):
		if method == 'DELETE' and endpoint.startswith('/ocs/v2.php/taskprocessing/task/'):
			self.deleted.append(int(endpoint.rsplit('/', 1)[1]))
			return None
		if endpoint == '/ocs/v2.php/taskprocessing/tasktypes':
			return {'types': self.tasktypes}
		if endpoint == '/ocs/v1.php/taskprocessing/schedule':
			self.scheduled.append(json)
			if json['type'] == REDACT:
				output = {'output': json['input']['input'].replace('Anna Müller', '<PERSON>').replace('+49 30 1234567', '<PHONE_NUMBER>')}
			else:
				output = {'contains_pii': self.contains}
			return {'task': {'id': len(self.scheduled), 'status': 'STATUS_SUCCESSFUL', 'output': output}}
		raise AssertionError(f'unexpected endpoint {endpoint}')


def _tools(nc):
	return {tool.name: tool.coroutine for tool in asyncio.run(text_anonymizer.get_tools(nc))}


def _stub_file(monkeypatch, content=PLAIN, error=None):
	"""Serve one file, id 12 at /notes.txt, whose text is ``content``, or fail reading it with ``error``."""
	async def get_file_id_by_path(nc, path):
		assert path == '/notes.txt', path
		return 12

	async def get_file_node(nc, file_id):
		assert file_id == 12, file_id
		return object()

	async def get_file_contents(nc, node):
		if error:
			raise RuntimeError(error)
		return content

	monkeypatch.setattr(text_anonymizer, 'get_file_id_by_path', get_file_id_by_path)
	monkeypatch.setattr(text_anonymizer, 'get_file_node', get_file_node)
	monkeypatch.setattr(text_anonymizer, 'get_file_contents', get_file_contents)


def test_available_only_with_the_redact_task_type():
	assert asyncio.run(text_anonymizer.is_available(_FakeNextcloudApp()))
	assert not asyncio.run(text_anonymizer.is_available(_FakeNextcloudApp(tasktypes=())))


def test_not_available_when_text_anonymizer_cannot_detect_the_language():
	# Text Anonymizer 0.2.0 analyzes every text as English and would miss personal data in German text
	assert not asyncio.run(text_anonymizer.is_available(_FakeNextcloudApp(languages=('en', 'de'))))


def test_contains_tool_only_with_its_task_type():
	assert 'contains_personal_data' in _tools(_FakeNextcloudApp())
	assert 'contains_personal_data' not in _tools(_FakeNextcloudApp(tasktypes=(REDACT,)))


def test_file_by_path_returns_only_the_redacted_text(monkeypatch):
	_stub_file(monkeypatch)
	nc = _FakeNextcloudApp()
	result = asyncio.run(_tools(nc)['get_redacted_file_content'](file_path='/notes.txt'))
	assert result == REDACTED, result
	assert 'Anna' not in result
	# No language is sent: Text Anonymizer detects it
	assert nc.scheduled == [{'type': REDACT, 'appId': 'context_agent', 'input': {'input': PLAIN}}], nc.scheduled


def test_file_by_link_returns_only_the_redacted_text(monkeypatch):
	_stub_file(monkeypatch)
	nc = _FakeNextcloudApp()
	result = asyncio.run(_tools(nc)['get_redacted_file_content_by_file_link'](file_url='https://nc.example.test/index.php/f/12'))
	assert result == REDACTED, result


def test_unreadable_file_is_reported_without_scheduling(monkeypatch):
	_stub_file(monkeypatch, error='Folder found at the given file id, skipping download')
	nc = _FakeNextcloudApp()
	result = asyncio.run(_tools(nc)['get_redacted_file_content'](file_path='/notes.txt'))
	assert result == text_anonymizer.UNREADABLE_FILE, result
	assert nc.scheduled == []


def test_a_too_large_file_does_not_point_to_a_tool_that_reads_it_unredacted(monkeypatch):
	# The real get_file_contents: its message for a large file suggests find_text_in_file,
	# which returns the original lines with the personal data in them
	_stub_file(monkeypatch)
	monkeypatch.setattr(text_anonymizer, 'get_file_contents', files_lib.get_file_contents)
	large = SimpleNamespace(
		is_dir=False,
		info=SimpleNamespace(fileid=12, mimetype='text/plain', content_length=files_lib.MAX_FILE_SIZE * 2),
	)

	async def get_file_node(nc, file_id):
		return large

	monkeypatch.setattr(text_anonymizer, 'get_file_node', get_file_node)
	nc = _FakeNextcloudApp()
	for name, argument in (
		('get_redacted_file_content', {'file_path': '/notes.txt'}),
		('get_redacted_file_content_by_file_link', {'file_url': 'https://nc.example.test/f/12'}),
	):
		result = asyncio.run(_tools(nc)[name](**argument))
		assert result == text_anonymizer.UNREADABLE_FILE, result
		assert 'Find lines' not in result and 'too large to download' not in result
	assert nc.scheduled == []


def test_empty_file_schedules_nothing(monkeypatch):
	_stub_file(monkeypatch, content='  \n')
	nc = _FakeNextcloudApp()
	assert asyncio.run(_tools(nc)['get_redacted_file_content'](file_path='/notes.txt')) == '  \n'
	assert nc.scheduled == []


def test_redact_text():
	nc = _FakeNextcloudApp()
	assert asyncio.run(_tools(nc)['redact_personal_data'](text=PLAIN)) == REDACTED


def test_every_text_anonymizer_task_is_deleted_once_its_result_is_taken(monkeypatch):
	# The task's input is the original text: it must not stay in Nextcloud until the TaskProcessing cleanup
	_stub_file(monkeypatch)
	nc = _FakeNextcloudApp()
	tools = _tools(nc)
	asyncio.run(tools['get_redacted_file_content'](file_path='/notes.txt'))
	asyncio.run(tools['get_redacted_file_content_by_file_link'](file_url='https://nc.example.test/f/12'))
	asyncio.run(tools['redact_personal_data'](text=PLAIN))
	asyncio.run(tools['contains_personal_data'](text=PLAIN))
	assert nc.deleted == [1, 2, 3, 4], nc.deleted


def test_contains_personal_data_passes_the_answer_on():
	nc = _FakeNextcloudApp(contains='false')
	assert asyncio.run(_tools(nc)['contains_personal_data'](text='The weather is nice.')) == 'false'
	assert nc.scheduled[0]['type'] == CONTAINS


def test_every_tool_is_read_only_for_the_user_alone():
	from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, static_classification

	for tool in asyncio.run(text_anonymizer.get_tools(_FakeNextcloudApp())):
		classification = static_classification(tool)
		assert classification.read_only, tool.name
		assert classification.radius == ImpulseRadius.SELF, tool.name


if __name__ == '__main__':
	import pytest

	sys.exit(pytest.main([__file__, '-v']))
