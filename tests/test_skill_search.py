# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from nc_py_api import AsyncNextcloudApp

from ex_app.lib import agent
from ex_app.lib.all_tools import skills
from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy, static_classification


class Client(AsyncNextcloudApp):
	def __init__(self, label):
		super().__init__()
		self.label = label
		self.rows = [
			{'name': f'{label}-{i:02}', 'description': 'Write a report ' * 10}
			for i in range(11)
		]
		self.rows.append({'name': 'spesen', 'description': 'Reisekosten abrechnen'})

	@property
	async def user(self):
		return self.label

	async def ocs(self, method, path, **kwargs):
		assert method == 'GET'
		if path == skills.LIST_STORE_SKILLS_URL:
			return {'skills': [dict(row, content='hidden') for row in self.rows]}
		assert path.endswith('/spesen')
		return {'content': 'Instructions for travel'}


def test_skill_lines_budget_and_explicit_names():
	rows = Client('user').rows
	assert skills.rank_skills(rows, 'report $user-09')[0] == rows[9]
	assert skills.rank_skills(rows, 'unrelated') == []
	assert skills.rank_skills([], 'report') == []
	full = skills.select_skill_lines(rows, 'REISEKOSTEN', 1000)
	assert full.endswith('- spesen: Reisekosten abrechnen\n')
	assert skills.select_skill_lines(rows, 'Reisekosten', len(full)) == full
	assert skills.select_skill_lines(rows, 'Reisekosten', len(full) - 1).endswith('- spesen\n')
	assert skills.select_skill_lines(rows, 'Reisekosten', 0) == ''


def test_search_is_read_only_and_scoped_to_caller():
	async def run():
		a, b = Client('alpha'), Client('beta')
		search = skills.get_skill_search(a)
		assert static_classification(search).read_only
		first = await search.ainvoke({})
		assert first['next_offset'] == 10
		second = await search.ainvoke({'offset': 10})
		assert second['next_offset'] is None
		assert first['skills'] + second['skills'] == a.rows
		assert 'error' in await search.ainvoke({'offset': -1})
		assert (await skills.get_skill_search(b).ainvoke({'query': 'alpha'}))['skills'] == []
		assert (await search.ainvoke({'query': 'report', 'offset': 10}))['skills'] == [a.rows[10]]
		a.rows.clear()
		await skills.list_skills_metadata.cache_invalidate(a)
		assert (await search.ainvoke({}))['skills'] == []

	asyncio.run(run())


@pytest.mark.parametrize('cap', ['0', '-1', 'invalid', '5000', '128', '100', '80', '1'])
def test_only_overflow_needs_search(monkeypatch, cap):
	nc = Client('test')
	tools = asyncio.run(skills.get_tools(nc))
	monkeypatch.setenv('CONTEXT_AGENT_SKILL_BUDGET', cap)
	monkeypatch.setattr(agent, 'get_tools', AsyncMock(return_value=tools))
	monkeypatch.setattr(agent, 'get_context_budget', AsyncMock(return_value=40000))
	monkeypatch.setattr(agent, 'get_confirmation_policy', AsyncMock(return_value=ConfirmationPolicy()))
	monkeypatch.setattr(agent, 'user_timezone_async', AsyncMock(return_value=None))
	seen = []

	async def respond(self, messages, config):
		prompt = messages[0].content
		seen.append(prompt)
		if cap not in ('128', '100', '80', '1'):
			assert 'search_skills' not in str(self.tools)
			assert '- spesen:' in prompt and '- test-00:' in prompt
			return AIMessage('done')
		assert 'search_skills' in str(self.tools)
		assert prompt == seen[0]
		assert '- spesen:' not in prompt
		assert ('- test-00' in prompt) == (cap != '1')
		assert ('- test-00:' in prompt) == (cap == '128')
		if len(seen) == 1:
			return AIMessage('', tool_calls=[dict(name='search_skills', args={'query': 'Reisekosten'}, id='lookup')])
		if len(seen) == 2:
			assert 'spesen' in messages[-1].content
			return AIMessage('', tool_calls=[dict(name='load_skill', args={'skill_name': 'spesen'}, id='load')])
		assert 'Instructions for travel' in messages[-1].content
		return AIMessage('done')

	monkeypatch.setattr(agent.ChatWithNextcloud, 'ainvoke', respond)
	task = {'input': {'input': 'Write a report', 'conversation_token': ''}}
	assert asyncio.run(agent.react(task, nc))['output'] == 'done'
	assert len(seen) == (3 if cap in ('128', '100', '80', '1') else 1)
	assert [t.name for t in tools] == ['load_skill', 'store_skill']


def test_word_pairs_break_ties_and_explicit_names_take_precedence():
	rows = [
		{'name': 'alpha', 'description': 'Notes about release schedules'},
		{'name': 'zulu', 'description': 'Release notes about schedules'},
	]
	assert skills.rank_skills(rows, 'release notes') == rows[::-1]
	assert skills.rank_skills(rows[::-1], 'release notes') == rows[::-1]
	assert skills.rank_skills(rows, 'release notes for $alpha') == rows
	assert skills.rank_skills(rows, 'release notes for `alpha`') == rows
	assert skills.rank_skills(rows[::-1], 'schedules') == rows


def test_unrelated_requests_and_unicode():
	rows = [
		{'name': 'convert', 'description': 'PDF für Café in Köln'},
		{'name': 'go', 'description': 'Go to a page'},
	]
	assert skills.rank_skills(rows, 'Bitte die ＰＤＦ für Cafe\u0301') == rows[:1]
	assert skills.rank_skills(rows, 'please do this for me') == []
	assert skills.rank_skills(rows, 'the') == []
	assert skills.rank_skills([{'name': 'the', 'description': 'the'}], '$the')[0]['name'] == 'the'


def test_oversized_description_does_not_block_later_matches():
	rows = [
		{'name': 'big', 'description': 'Receipts ' * 100},
		{'name': 'small', 'description': 'Receipts'},
	]
	hint = skills.select_skill_lines([], 'x', 1000)
	expected = hint + '- big\n- small: Receipts\n'
	assert skills.select_skill_lines(rows, '$big receipts', len(expected)) == expected
	assert skills.select_skill_lines(rows, '$big receipts', len(hint) - 1) == ''


def test_budget_does_not_enable_disabled_skills(monkeypatch):
	nc = Client('no-skills')
	monkeypatch.setenv('CONTEXT_AGENT_SKILL_BUDGET', '128')
	monkeypatch.setattr(agent, 'get_tools', AsyncMock(return_value=[]))
	monkeypatch.setattr(agent, 'get_context_budget', AsyncMock(return_value=40000))
	monkeypatch.setattr(agent, 'get_confirmation_policy', AsyncMock(return_value=ConfirmationPolicy()))
	monkeypatch.setattr(agent, 'user_timezone_async', AsyncMock(return_value=None))
	list_metadata = AsyncMock()
	monkeypatch.setattr(agent, 'list_skills_metadata', list_metadata)

	async def respond(self, messages, config):
		assert 'search_skills' not in str(self.tools)
		assert 'load_skill' not in messages[0].content
		return AIMessage('done')

	monkeypatch.setattr(agent.ChatWithNextcloud, 'ainvoke', respond)
	task = {'input': {'input': 'Write a report', 'conversation_token': ''}}
	assert asyncio.run(agent.react(task, nc))['output'] == 'done'
	list_metadata.assert_not_awaited()


def test_plural_matching_preserves_exact_name():
	rows = [
		{'name': 'invoicing', 'description': 'Extract invoice totals'},
		{'name': 'invoices', 'description': 'Billing'},
	]
	assert skills.rank_skills(rows, 'invoices') == rows[::-1]
	assert skills.rank_skills(rows, 'invoice totals')[0] == rows[0]
	assert 'invoices:' in skills.select_skill_lines(rows, '$invoices', 500)


def test_no_shared_terms_keeps_names_and_short_descriptions_if_they_fit():
	rows = Client('user').rows
	hint = skills.select_skill_lines([], 'Dienstfahrt', 1024)
	directory = skills.select_skill_lines(rows, 'Dienstfahrt', 1024).splitlines(keepends=True)[0]
	assert 'all names' in directory
	names = ''.join(f"- {row['name']}\n" for row in rows)
	limit = len(directory) + len(names)
	assert skills.select_skill_lines(rows, 'Dienstfahrt', limit - 1) == hint
	result = skills.select_skill_lines(rows, 'Dienstfahrt', limit)
	assert len(result) == limit
	assert set(result[len(directory):].splitlines()) == set(names.splitlines())
	with_short = skills.select_skill_lines(rows, 'Dienstfahrt', limit + len(': Reisekosten abrechnen'))
	assert '- spesen: Reisekosten abrechnen\n' in with_short
	assert with_short.count(': ') == 1


def test_cross_language_lookup_distinguishes_complete_and_partial_lists():
	rows = [
		{'name': 'create-meeting-agenda', 'description': 'Create a weekly meeting agenda.'},
		{'name': 'translation', 'description': 'Translate a document.'},
	]
	directory = skills.select_skill_lines(rows, 'Teammeeting vorbereiten', 300)
	assert 'all names' in directory and 'load_skill directly' in directory
	assert '- create-meeting-agenda: Create a weekly meeting agenda.' in directory
	assert '- translation:' in directory
	partial = skills.select_skill_lines(rows, 'meeting', 300)
	assert 'all names' not in partial
	assert 'search_skills' in partial and '- translation' not in partial


def test_complete_directory_never_overflows_or_claims_missing_names():
	rows = Client('test').rows
	for space in range(550):
		text = skills.select_skill_lines(rows, 'Tagesordnung', space)
		assert len(text) <= space
		if 'all names' in text:
			assert all(f"- {row['name']}" in text for row in rows)
		else:
			assert not text or 'search_skills' in text


def test_explicit_browse_still_returns_all_23_skills():
	async def run():
		nc = Client('catalogue')
		nc.rows = [{'name': f'item-{i:02}', 'description': 'Example'} for i in reversed(range(23))]
		search = skills.get_skill_search(nc)
		pages = [await search.ainvoke({'query': '', 'offset': i}) for i in (0, 10, 20)]
		assert [page['next_offset'] for page in pages] == [10, 20, None]
		assert [len(page['skills']) for page in pages] == [10, 10, 3]
		assert [row for page in pages for row in page['skills']] == list(reversed(nc.rows))

	asyncio.run(run())
