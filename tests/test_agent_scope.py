# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scope check: which items a call touches, what the Assistant says about them,
and that calls outside the scope never reach the tool.

Runnable standalone (``python tests/test_agent_scope.py``) or via pytest.
No network: the Nextcloud client is a fake that answers the scope requests.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langchain_core.tools import tool  # noqa: E402

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, get_impulse_hook, highlighted_arguments, impulse  # noqa: E402
from ex_app.lib.all_tools.lib.scope import (  # noqa: E402
	MAX_CHECKED_ITEMS,
	NEW_ITEM,
	OutOfScopeError,
	add_created_item,
	ScopeCheckError,
	add_scope_check,
	filter_files_in_scope,
	filter_items_in_scope,
	find_out_of_scope,
	forget_scope,
	get_scope_items,
	make_request_access_tool,
	new_item_in,
	scoped,
	unscoped,
)
from ex_app.lib.graph import OUTCOME_KEY, OUTCOME_OUT_OF_SCOPE, answer_out_of_scope_calls, find_repeated_calls  # noqa: E402


class FakeNextcloud:
	"""Answers the capabilities, the default agent and scope checks from a set of allowed items."""

	def __init__(self, user='alice', allowed=(), supported=True):
		self.test_user = user
		self.allowed = set(allowed)
		self.supported = supported
		self.requests = []
		self.entries = []

	@property
	async def user(self):
		return self.test_user

	@property
	async def capabilities(self):
		return {'assistant': {'version': '4.4.0', 'agent_scope': self.supported}}

	async def ocs(self, method, url, params=None, json=None, **kwargs):
		self.requests.append(url)
		self.params = params
		if url.endswith('/api/v1/agent'):
			return {'agent': {'id': 99, 'isUnrestricted': False}}
		if url.endswith('/scope-checks'):
			agent_id = int(url.split('/')[-2])
			self.json = json
			return {'inScope': [(agent_id, item['app'], item['itemId']) in self.allowed for item in json['items']]}
		_, _, rest = url.partition('/api/v1/scope/')
		if '/' not in rest:
			return {'isUnrestricted': False, 'entries': self.entries}
		agent_id, app, *item = rest.split('/', 2)
		return {'inScope': (int(agent_id), app, item[0] if item else None) in self.allowed}


def _board_scope(board_id):
	return 'deck', f'board:{board_id}'


@tool
@impulse(ImpulseRadius.GROUP)
@scoped(_board_scope)
async def list_board_cards(board_id: int):
	"""List the cards of a board."""
	return f'cards of {board_id}'


@tool
@unscoped
async def list_boards():
	"""List the boards."""
	return 'boards'


@tool
async def list_tables():
	"""List the tables."""
	return 'tables'


def _failing_scope(board_id):
	raise RuntimeError('lookup failed')


@tool
@scoped(_failing_scope)
async def broken_tool(board_id: int):
	"""A tool whose items cannot be found out."""


def run(coro):
	return asyncio.run(coro)


def test_declared_items_are_checked():
	assert run(get_scope_items(list_board_cards, {'board_id': 3}, 'deck')) == [('deck', 'board:3')]


def test_unscoped_tools_touch_nothing():
	assert run(get_scope_items(list_boards, {}, 'deck')) == []


def test_tools_without_items_are_checked_by_their_app():
	assert run(get_scope_items(list_tables, {}, 'tables')) == [('tables', None)]


def test_tools_of_modules_outside_the_scope_touch_nothing():
	assert run(get_scope_items(list_tables, {}, 'weather')) == []


def test_tools_of_unknown_modules_are_an_app_of_their_own():
	assert run(get_scope_items(list_tables, {}, 'something_new')) == [('something_new', None)]


def test_a_failing_lookup_keeps_the_call_from_running():
	try:
		run(get_scope_items(broken_tool, {'board_id': 1}, 'deck'))
	except ScopeCheckError:
		return
	raise AssertionError('a failing hook must not open up an item')


def test_items_outside_the_scope_are_reported():
	nc = FakeNextcloud(allowed={(99, 'deck', 'board:1')})

	async def check():
		return (
			await find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck'),
			await find_out_of_scope(nc, list_board_cards, {'board_id': 2}, 'deck'),
		)

	allowed, denied = run(check())
	assert allowed == []
	assert denied == [('deck', 'board:2')]


def test_the_scope_of_the_agent_of_the_user_is_checked():
	nc = FakeNextcloud(user='bob', allowed={(99, 'deck', 'board:1')})
	assert run(find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck')) == []
	assert any(url.endswith('/api/v1/agent') for url in nc.requests)


def test_a_missing_agent_keeps_the_call_from_running():
	class NoAgent(FakeNextcloud):
		async def ocs(self, method, url, **kwargs):
			raise RuntimeError('404')

	try:
		run(find_out_of_scope(NoAgent(user='hank'), list_board_cards, {'board_id': 1}, 'deck'))
	except ScopeCheckError:
		return
	raise AssertionError('without the agent nothing may run')


def test_everything_runs_when_the_assistant_keeps_no_scope():
	nc = FakeNextcloud(user='carol', supported=False)
	assert run(find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck')) == []
	assert nc.requests == []


class NoCapabilities(FakeNextcloud):
	@property
	async def capabilities(self):
		raise RuntimeError('503')


def test_a_failed_capabilities_request_does_not_turn_the_scope_off():
	nc = NoCapabilities(user='rosa')
	for check in (
		lambda: find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck'),
		lambda: filter_files_in_scope(nc, ['Other/notes.md']),
	):
		try:
			run(check())
		except ScopeCheckError:
			continue
		raise AssertionError('nothing may run while the scope is unknown')
	# the item exists already, so registering it must not fail the creation
	run(add_created_item(nc, 'deck', 'board:12'))


def test_no_assistant_app_means_no_scope():
	class NoAssistant(FakeNextcloud):
		@property
		async def capabilities(self):
			return {'files': {}}

	assert run(find_out_of_scope(NoAssistant(user='sven'), list_board_cards, {'board_id': 1}, 'deck')) == []


def test_many_items_are_checked_in_few_requests():
	from ex_app.lib.all_tools.lib.scope import attached_file_ids

	items = [('deck', f'board:{i}') for i in range(MAX_CHECKED_ITEMS + 1)]
	nc = FakeNextcloud(user='tina', allowed={(99, 'deck', 'board:7'), (99, 'deck', f'board:{MAX_CHECKED_ITEMS}')})

	async def check():
		attached_file_ids.set((21,))
		return await filter_items_in_scope(nc, items + items)

	assert run(check()) == {('deck', 'board:7'), ('deck', f'board:{MAX_CHECKED_ITEMS}')}
	assert len([url for url in nc.requests if url.endswith('/agent/99/scope-checks')]) == 2
	assert nc.json['attachedFileIds'] == [21]


def test_a_failed_or_incomplete_check_of_many_items_opens_nothing_up():
	class Broken(FakeNextcloud):
		def __init__(self, answer, **kwargs):
			super().__init__(**kwargs)
			self.answer = answer

		async def ocs(self, method, url, **kwargs):
			if not url.endswith('/scope-checks'):
				return await super().ocs(method, url, **kwargs)
			if self.answer is None:
				raise RuntimeError('500')
			return {'inScope': self.answer}

	for user, answer in (('uma', None), ('vera', [])):
		try:
			run(filter_items_in_scope(Broken(answer, user=user), [('deck', 'board:1')]))
		except ScopeCheckError:
			continue
		raise AssertionError('an unanswered item must not be left out silently or opened up')


def test_answers_are_cached_until_forgotten():
	nc = FakeNextcloud(user='dave', allowed=set())

	async def check_twice():
		await find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck')
		await find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck')
		before = len(scope_requests())
		forget_scope('dave')
		await find_out_of_scope(nc, list_board_cards, {'board_id': 1}, 'deck')
		return before, len(scope_requests())

	def scope_requests():
		return [url for url in nc.requests if '/api/v1/scope/' in url]

	before, after = run(check_twice())
	assert before == 1
	assert after == 2


@tool
@new_item_in('deck')
async def create_board(title: str):
	"""Create a board."""


def test_creating_is_checked_as_a_new_item_of_its_app():
	nc = FakeNextcloud(user='quinn', allowed={(99, 'deck', NEW_ITEM)})
	assert run(find_out_of_scope(nc, create_board, {'title': 'Sprint 13'}, 'deck')) == []
	assert nc.requests[-1].endswith('/scope/99/deck/new')

	# answers are cached per user, so another user has nothing in scope
	assert run(find_out_of_scope(FakeNextcloud(user='petra'), create_board, {'title': 'Sprint 13'}, 'deck')) == [('deck', NEW_ITEM)]


def test_a_refused_creation_tells_the_model_to_ask_for_new_items_only():
	message = str(OutOfScopeError([('deck', NEW_ITEM)]))
	assert 'creating new items in app "deck"' in message
	assert 'with the app and item "new"' in message
	assert '"new"' not in str(OutOfScopeError([('deck', 'board:2')]))


def test_file_paths_keep_their_slashes_in_the_url():
	@tool
	@scoped(lambda path: ('files', f'path:{path}'))
	async def read_file(path: str):
		"""Read a file."""

	nc = FakeNextcloud(user='erin', allowed={(99, 'files', 'path:/Projects/plan.md')})

	async def check():
		return await find_out_of_scope(nc, read_file, {'path': '/Projects/plan.md'}, 'files')

	assert run(check()) == []
	assert nc.requests[-1].endswith('/scope/99/files/path:/Projects/plan.md')


def test_a_checked_tool_refuses_calls_outside_the_scope():
	@tool
	@impulse(ImpulseRadius.GROUP)
	@scoped(_board_scope)
	async def get_board(board_id: int):
		"""Get a board."""
		calls.append(board_id)
		return 'board'

	calls = []
	nc = FakeNextcloud(user='frank', allowed={(99, 'deck', 'board:1')})
	add_scope_check(nc, get_board, 'deck')

	async def call(board_id):
		return await get_board.ainvoke({'board_id': board_id})

	assert run(call(1)) == 'board'
	try:
		run(call(2))
	except OutOfScopeError as e:
		assert e.items == [('deck', 'board:2')]
	else:
		raise AssertionError('a call outside the scope must not run')
	assert calls == [1]
	# the confirmation markers stay on the tool
	assert get_impulse_hook(get_board) is not None


def test_out_of_scope_calls_are_answered_together_with_their_batch():
	tool_calls = [
		{'id': 'a', 'name': 'list_board_cards', 'args': {'board_id': 2}},
		{'id': 'b', 'name': 'add_card', 'args': {'board_id': 1}},
	]
	answers = answer_out_of_scope_calls(tool_calls, {'a': 'Not in the scope'})
	assert [m.tool_call_id for m in answers] == ['a', 'b']
	assert answers[0].content == 'Not in the scope'
	assert answers[0].additional_kwargs == {OUTCOME_KEY: OUTCOME_OUT_OF_SCOPE}
	# the other call is told it was not refused itself
	assert 'was not refused' in answers[1].content
	assert 'Not run' in answers[1].content
	assert answers[1].additional_kwargs == {}


def test_request_access_reports_whether_the_user_granted_it():
	nc = FakeNextcloud(user='grace', allowed={(99, 'deck', 'board:1')})
	request_access = make_request_access_tool(nc)

	async def call(item):
		return await request_access.ainvoke({'app': 'deck', 'item': item, 'reason': 'The user asked for it'})

	assert 'gave you access' in run(call('board:1'))
	assert 'did not give you access' in run(call('board:2'))


def test_request_access_turns_away_made_up_items_before_the_user_is_asked():
	request_access = make_request_access_tool(FakeNextcloud(user='heidi'))
	# as a tool named it
	assert run(get_scope_items(request_access, {'app': 'calendar', 'item': 'calendar:personal', 'reason': 'r'}, None)) == []
	assert run(get_scope_items(request_access, {'app': 'deck', 'reason': 'r'}, None)) == []
	assert run(get_scope_items(request_access, {'app': 'files', 'item': 'file:5731', 'reason': 'r'}, None)) == []
	assert run(get_scope_items(request_access, {'app': 'deck', 'item': NEW_ITEM, 'reason': 'r'}, None)) == []
	try:
		run(get_scope_items(request_access, {'app': 'files', 'item': 'id:5731', 'reason': 'r'}, None))
	except ScopeCheckError as e:
		assert 'file:<file ID>' in str(e)
	else:
		raise AssertionError('a file named in a form the Assistant does not take must not reach the user')
	for args in ({'app': 'calendar', 'item': 'Deck: Sprint 12'}, {'app': 'Deck'}, {'app': 'deck', 'item': 12}, {'app': 'mail', 'item': NEW_ITEM}):
		try:
			run(get_scope_items(request_access, {**args, 'reason': 'r'}, None))
		except ScopeCheckError as e:
			assert 'Call the tool you need first' in str(e)
		else:
			raise AssertionError(f'{args} must not reach the user')


def test_request_access_turns_away_files_that_do_not_exist():
	from unittest.mock import AsyncMock, patch

	missing = AsyncMock(side_effect=Exception('File not found: /x.md'))
	with patch('ex_app.lib.all_tools.lib.files.get_file_id_by_path', missing):
		request_access = make_request_access_tool(FakeNextcloud(user='lena'))
		try:
			run(get_scope_items(request_access, {'app': 'files', 'item': 'path:/x.md', 'reason': 'r'}, None))
		except ScopeCheckError as e:
			assert 'find_file_by_name' in str(e)
		else:
			raise AssertionError('a path that does not exist must not reach the user')
		# the root always exists
		assert run(get_scope_items(request_access, {'app': 'files', 'item': 'path:/', 'reason': 'r'}, None)) == []
	found = AsyncMock(return_value=12)
	with patch('ex_app.lib.all_tools.lib.files.get_file_id_by_path', found):
		request_access = make_request_access_tool(FakeNextcloud(user='lena'))
		assert run(get_scope_items(request_access, {'app': 'files', 'item': 'path:/Projects/Sub/x.md', 'reason': 'r'}, None)) == []


def test_request_access_takes_the_path_literally():
	from unittest.mock import patch

	async def propfind(_nc, _user_id, path):
		return 12 if path == '/My Photos/cat.jpg' else None

	with patch('ex_app.lib.all_tools.lib.files._propfind_file_id', propfind):
		request_access = make_request_access_tool(FakeNextcloud(user='lena'))
		assert run(get_scope_items(request_access, {'app': 'files', 'item': 'path:/My Photos/cat.jpg', 'reason': 'r'}, None)) == []
		try:
			# the Assistant would not find this one, so confirming it would grant nothing
			run(get_scope_items(request_access, {'app': 'files', 'item': 'path:/My%20Photos/cat.jpg', 'reason': 'r'}, None))
		except ScopeCheckError as e:
			assert 'find_file_by_name' in str(e)
		else:
			raise AssertionError('an encoded path must not reach the user')


def test_request_access_takes_long_paths():
	from unittest.mock import AsyncMock, patch

	with patch('ex_app.lib.all_tools.lib.files.get_file_id_by_path', AsyncMock(return_value=12)):
		request_access = make_request_access_tool(FakeNextcloud(user='lena'))
		item = 'path:/' + 'Documents/' * 100 + 'plan.md'
		assert run(get_scope_items(request_access, {'app': 'files', 'item': item, 'reason': 'r'}, None)) == []


def test_request_access_shows_the_reason_rather_than_the_ids():
	request_access = make_request_access_tool(FakeNextcloud(user='ivan'))
	args = {'app': 'deck', 'item': 'board:1', 'reason': 'The user asked for the cards'}
	assert highlighted_arguments(request_access, args) == ['reason']


def test_files_are_listed_when_their_folder_is_in_scope():
	nc = FakeNextcloud(user='judy', allowed={(99, 'files', 'path:/Projects'), (99, 'files', 'path:/')})
	paths = ['Projects/plan.md', 'Other/notes.md', 'top.txt']
	assert run(filter_files_in_scope(nc, paths)) == {'Projects/plan.md', 'top.txt'}


def test_a_file_in_scope_on_its_own_is_listed_without_its_neighbours():
	nc = FakeNextcloud(user='wim')
	nc.entries = [
		{'app': 'deck', 'itemId': None, 'name': None},
		{'app': 'files', 'itemId': 'file:12', 'name': '/Other/plan.pdf'},
		{'app': 'files', 'itemId': 'file:13', 'name': None},
	]
	assert run(filter_files_in_scope(nc, ['Other/plan.pdf', 'Other/notes.md'])) == {'Other/plan.pdf'}


def test_all_files_are_listed_when_the_assistant_keeps_no_scope():
	nc = FakeNextcloud(user='ken', supported=False)
	assert run(filter_files_in_scope(nc, ['Other/notes.md'])) == {'Other/notes.md'}


def test_a_created_item_is_sent_to_the_assistant():
	nc = FakeNextcloud(user='mia')
	sent = []
	original = nc.ocs

	async def ocs(method, url, **kwargs):
		if url.endswith('/agent/created-items'):
			sent.append((method, kwargs.get('json')))
			return {'added': True}
		return await original(method, url, **kwargs)

	nc.ocs = ocs
	run(add_created_item(nc, 'deck', 'board:12'))
	assert sent == [('POST', {'app': 'deck', 'itemId': 'board:12'})]


def test_a_created_item_is_not_sent_without_a_scope():
	nc = FakeNextcloud(user='nico', supported=False)
	run(add_created_item(nc, 'deck', 'board:12'))
	assert nc.requests == []


def test_a_failing_registration_does_not_fail_the_creation():
	nc = FakeNextcloud(user='olga')

	async def ocs(method, url, **kwargs):
		raise RuntimeError('500')

	nc.ocs = ocs
	run(add_created_item(nc, 'deck', 'board:12'))


def test_attached_files_go_along_with_file_checks_only():
	from ex_app.lib.all_tools.lib.scope import attached_file_ids, is_in_scope

	nc = FakeNextcloud(user='pia')

	async def check():
		attached_file_ids.set((21, 35))
		await is_in_scope(nc, 99, 'files', 'path:/Other/notes.md')
		files_params = nc.params
		await is_in_scope(nc, 99, 'deck', 'board:1')
		return files_params, nc.params

	files_params, deck_params = run(check())
	assert files_params == {'attachedFileIds': '21,35'}
	assert deck_params is None


def _refused_turn(call_id):
	from langchain_core.messages import AIMessage

	call = {'id': call_id, 'name': 'list_board_cards', 'args': {'board_id': 3}}
	return [AIMessage(content='', tool_calls=[call])] + answer_out_of_scope_calls([call], {call_id: 'Not in the scope'})


def test_a_call_refused_twice_for_its_scope_is_not_tried_again():
	from langchain_core.messages import AIMessage, HumanMessage

	pending = AIMessage(content='', tool_calls=[{'id': 'c3', 'name': 'list_board_cards', 'args': {'board_id': 3}}])
	messages = [HumanMessage(content='show the cards')] + _refused_turn('c1') + _refused_turn('c2') + [pending]
	assert find_repeated_calls(messages) == {'c3': 'failed'}


def test_a_refused_call_may_run_again_after_access_was_asked_for():
	from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

	ask = AIMessage(content='', tool_calls=[{'id': 'r1', 'name': 'request_access', 'args': {'app': 'deck', 'item': 'board:3', 'reason': 'r'}}])
	granted = ToolMessage(content='The user gave you access', tool_call_id='r1', name='request_access')
	pending = AIMessage(content='', tool_calls=[{'id': 'c3', 'name': 'list_board_cards', 'args': {'board_id': 3}}])
	messages = [HumanMessage(content='show the cards')] + _refused_turn('c1') + _refused_turn('c2') + [ask, granted, pending]
	assert find_repeated_calls(messages) == {}


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
