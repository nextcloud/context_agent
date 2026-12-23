# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The tools of the apps with container items declare which items a call touches.

A tool without a declaration is not let through item by item: it needs the whole
app in scope, so a forgotten one only shows up as an access the user cannot give
for a single board. This checks every tool of those modules has one, and that
the declarations name the right items.

Run standalone (``python tests/test_scope_markers.py``) or via pytest.
No network: the clients are fakes.
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS_DIR))
sys.path.insert(0, TESTS_DIR)

import test_deck_board_radius as deck_fakes  # noqa: E402
import test_openapi_tools as openapi_fakes  # noqa: E402
import test_tables_label as tables_fakes  # noqa: E402
import test_tool_classification_markers as markers  # noqa: E402

from ex_app.lib.all_tools import (  # noqa: E402
	calendar,
	calendar_advanced_search,
	circles,
	context_chat,
	deck,
	files,
	image_edit,
	mail,
	openapi,
	search,
	shares,
	tables,
	talk,
)
from ex_app.lib.all_tools.lib.calendar_search import CalendarCollection  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import _tool_action  # noqa: E402
from ex_app.lib.all_tools.lib.scope import NEW_ITEM, _SCOPE_HOOK_ATTR, _UNSCOPED_ATTR, ScopeCheckError, get_scope_items  # noqa: E402

# Modules whose tools are checked item by item; the others are checked by their app
SCOPED_MODULES = {
	'files', 'shares', 'audio2text', 'image_edit', 'context_chat', 'search', 'nextcloud_links',
	'deck', 'talk', 'calendar', 'calendar_advanced_search', 'mail', 'tables', 'forms', 'collectives',
}


def _undeclared(tool):
	action = _tool_action(tool)
	return not (getattr(action, _UNSCOPED_ATTR, False) or callable(getattr(action, _SCOPE_HOOK_ATTR, None)))


def test_every_tool_of_the_scoped_modules_declares_its_items():
	built = markers._build_all_tools()
	undeclared = [
		f'{module_name}.{tool.name}'
		for module_name in SCOPED_MODULES
		for tool in built[module_name]
		if _undeclared(tool)
	]
	assert not undeclared, 'Tools without a scope declaration:\n' + '\n'.join(undeclared)


def _items(module, nc, tool_name, **args):
	tools = {t.name: t for t in asyncio.run(module.get_tools(nc))}
	return asyncio.run(get_scope_items(tools[tool_name], args, None))


def test_files_are_checked_by_their_path():
	nc = markers._FakeNextcloudApp()
	assert _items(files, nc, 'get_file_content', file_path='Projects/plan.md') == [('files', 'path:/Projects/plan.md')]
	# listing works everywhere, it leaves out the files outside the scope itself
	assert _items(files, nc, 'get_file_tree') == []
	assert _items(files, nc, 'find_file_by_name', name='plan') == []


def _file_tools():
	return {t.name: t for t in asyncio.run(files.get_tools(markers._FakeNextcloudApp()))}


def test_the_file_tree_lists_all_folders_but_only_the_files_in_scope():
	from unittest.mock import patch

	nodes = [
		SimpleNamespace(user_path='Projects/', is_dir=True),
		SimpleNamespace(user_path='Projects/plan.md', is_dir=False),
		SimpleNamespace(user_path='Other/', is_dir=True),
		SimpleNamespace(user_path='Other/notes.md', is_dir=False),
	]
	tools = _file_tools()

	async def in_scope(_nc, paths):
		return {path for path in paths if path.startswith('Projects/')}

	with patch.object(files, 'AsyncFilesAPI', lambda _session: SimpleNamespace(listdir=AsyncMock(return_value=nodes))), \
			patch.object(files, 'filter_files_in_scope', in_scope):
		listed = asyncio.run(tools['get_file_tree'].coroutine(path='/', depth=2))
	assert listed == {
		'entries': ['Projects/', 'Projects/plan.md', 'Other/'],
		'not_listed': 'Files in these folders are outside your scope and not listed: /Other.'
			' If the user wants them, call request_access with app "files" and item "path:<folder>", or "path:<file>" for a single file.',
	}


def test_boards_outside_the_scope_are_listed_by_name_only():
	import json
	from unittest.mock import patch

	from ex_app.lib.all_tools import deck

	boards = [
		{'id': 1, 'title': 'Sprint', 'labels': [{'title': 'Urgent'}], 'users': [{'uid': 'bob'}], 'deletedAt': 0},
		{'id': 2, 'title': 'Private', 'labels': [{'title': 'Salary'}], 'users': [{'uid': 'bob'}], 'deletedAt': 0},
	]
	response = SimpleNamespace(status_code=200, json=lambda: boards)

	async def in_scope(_nc, items):
		return {item for item in items if item == ('deck', 'board:1')}

	tools = {t.name: t for t in asyncio.run(deck.get_tools(markers._FakeNextcloudApp()))}
	with patch.object(deck, 'nc_request', AsyncMock(return_value=response)), \
			patch.object(deck, 'filter_items_in_scope', in_scope):
		listed = json.loads(asyncio.run(tools['list_boards'].coroutine()))
	assert listed == [boards[0], {'id': 2, 'title': 'Private', 'in_scope': False}]


def test_the_file_tree_is_a_plain_list_when_nothing_is_left_out():
	from unittest.mock import patch

	nodes = [SimpleNamespace(user_path='Projects/', is_dir=True), SimpleNamespace(user_path='Projects/plan.md', is_dir=False)]
	tools = _file_tools()

	async def in_scope(_nc, paths):
		return set(paths)

	with patch.object(files, 'AsyncFilesAPI', lambda _session: SimpleNamespace(listdir=AsyncMock(return_value=nodes))), \
			patch.object(files, 'filter_files_in_scope', in_scope):
		assert asyncio.run(tools['get_file_tree'].coroutine(path='/')) == ['Projects/', 'Projects/plan.md']


def test_finding_a_file_by_name_gives_only_its_path():
	from unittest.mock import patch

	node = SimpleNamespace(user_path='Projects/Sub/x.md', name='x.md', is_dir=False, info=SimpleNamespace(size=12))
	tools = _file_tools()
	with patch.object(files, 'AsyncFilesAPI', lambda _session: SimpleNamespace(find=AsyncMock(return_value=[node]))):
		assert asyncio.run(tools['find_file_by_name'].coroutine(name='x.md')) == ['Projects/Sub/x.md']


def test_wildcards_in_a_searched_name_are_taken_as_typed():
	from unittest.mock import patch

	# the search treats _ as any character, so it also finds myXfile.md
	nodes = [
		SimpleNamespace(user_path='A/my_file.md', name='my_file.md', is_dir=False),
		SimpleNamespace(user_path='A/myXfile.md', name='myXfile.md', is_dir=False),
	]
	tools = _file_tools()
	with patch.object(files, 'AsyncFilesAPI', lambda _session: SimpleNamespace(find=AsyncMock(return_value=nodes))):
		assert asyncio.run(tools['find_file_by_name'].coroutine(name='my_file')) == ['A/my_file.md']


def test_moving_a_file_needs_the_source_and_the_destination():
	nc = markers._FakeNextcloudApp()
	assert _items(files, nc, 'move_file', source_path='/A/x.md', destination_path='/B/x.md') == [
		('files', 'path:/A/x.md'), ('files', 'path:/B/x.md'),
	]


def test_a_conversion_needs_the_folder_it_writes_to():
	nc = markers._FakeNextcloudApp()

	def items(**args):
		return _items(files, nc, 'convert_file', target_mime_type='application/pdf', **args)

	assert items(source_path='/A/x.md', destination_path='/B/x.pdf') == [('files', 'path:/A/x.md'), ('files', 'path:/B/x.pdf')]
	# without a destination it writes next to its source
	assert items(source_path='/A/x.md') == [('files', 'path:/A/x.md'), ('files', 'path:/A')]
	assert items(source_path='x.md') == [('files', 'path:/x.md'), ('files', 'path:/')]


def test_files_reached_by_id_or_link_are_checked_by_their_id():
	nc = markers._FakeNextcloudApp()
	assert _items(files, nc, 'get_file_path_by_id', file_id=42) == [('files', 'file:42')]
	assert _items(files, nc, 'get_file_content_by_file_link', file_url='https://cloud.test/f/42') == [('files', 'file:42')]


def test_the_folder_tree_is_always_listed():
	assert _items(files, markers._FakeNextcloudApp(), 'get_folder_tree', depth=2) == []


def test_deck_cards_are_checked_by_their_board():
	nc = deck_fakes._FakeAsyncNc(deck_fakes._board())
	assert _items(deck, nc, 'add_card', board_id=5, stack_id=1, title='x') == [('deck', 'board:5')]
	assert _items(deck, nc, 'list_boards') == []
	# a new board needs Deck or any of its boards in scope, it enters the scope once created
	assert _items(deck, nc, 'create_board', title='x') == [('deck', NEW_ITEM)]


def test_a_new_board_is_added_to_the_scope():
	class CreatingAdapter(deck_fakes._FakeAdapter):
		async def request(self, method, url, headers=None, json=None):
			if method == 'POST' and url.endswith('/boards'):
				return deck_fakes._FakeResponse({'id': 12, 'title': json['title']})
			return await super().request(method, url, headers=headers, json=json)

	nc = deck_fakes._FakeAsyncNc(deck_fakes._board())
	nc._session.adapter = CreatingAdapter(nc)
	added = AsyncMock()
	with patch.object(deck, 'add_created_item', added):
		tools = {t.name: t for t in asyncio.run(deck.get_tools(nc))}
		asyncio.run(tools['create_board'].coroutine(title='Sprint 13'))
	added.assert_awaited_once_with(nc, 'deck', 'board:12')


def test_deck_comments_are_checked_by_the_board_of_their_card():
	nc = deck_fakes._FakeAsyncNc(deck_fakes._board())
	assert _items(deck, nc, 'add_card_comment', card_id=10, message='hi') == [('deck', 'board:5')]


def test_talk_conversations_are_checked_by_their_token():
	nc = markers._FakeNextcloudApp()
	nc.talk.get_user_conversations = AsyncMock(return_value=[SimpleNamespace(display_name='Team sync', token='abc123')])
	assert _items(talk, nc, 'send_message_to_conversation', conversation_name='Team sync', message='hi') == [
		('spreed', 'conversation:abc123'),
	]
	assert _items(talk, nc, 'share_file_to_conversation', conversation_name='Team sync', file_path='/A/x.md') == [
		('spreed', 'conversation:abc123'), ('files', 'path:/A/x.md'),
	]
	assert _items(talk, nc, 'list_talk_conversations') == []
	assert _items(talk, nc, 'create_public_conversation', conversation_name='New') == [('spreed', NEW_ITEM)]


CALENDARS_PROPFIND = '''<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:">
	<d:response><d:href>/remote.php/dav/calendars/alice/</d:href><d:propstat><d:prop/></d:propstat></d:response>
	<d:response><d:href>/remote.php/dav/calendars/alice/personal/</d:href>
		<d:propstat><d:prop><d:displayname>Personal</d:displayname></d:prop></d:propstat></d:response>
	<d:response><d:href>/remote.php/dav/calendars/alice/team%20plans/</d:href>
		<d:propstat><d:prop><d:displayname>Team plans</d:displayname></d:prop></d:propstat></d:response>
	<d:response><d:href>/remote.php/dav/calendars/alice/work/</d:href>
		<d:propstat><d:prop><d:displayname>Work</d:displayname></d:prop></d:propstat></d:response>
	<d:response><d:href>/remote.php/dav/calendars/alice/work-1/</d:href>
		<d:propstat><d:prop><d:displayname>Work</d:displayname></d:prop></d:propstat></d:response>
</d:multistatus>'''


def _calendar_items(tool_name, **args):
	async def propfind(*_args, **_kwargs):
		return SimpleNamespace(text=CALENDARS_PROPFIND)

	nc = markers._FakeNextcloudApp()
	nc.app_cfg = SimpleNamespace(endpoint='http://nc.test')
	# calendar opens a synchronous client for CalDAV, which needs a configured app
	with patch('ex_app.lib.nc_clients.NextcloudApp', MagicMock), patch.object(calendar, 'nc_dav_request', propfind):
		return _items(calendar, nc, tool_name, **args)


def test_calendars_are_checked_by_their_uri():
	assert _calendar_items('add_task', calendar_name='Team plans', title='x', description='y') == [
		('calendar', 'calendar:team plans'),
	]
	assert _calendar_items('list_calendars') == []


def test_all_calendars_of_the_same_name_are_checked():
	# the tools may use either of them
	assert _calendar_items('list_tasks', calendar_name='Work') == [
		('calendar', 'calendar:work'), ('calendar', 'calendar:work-1'),
	]


def test_tasks_of_all_calendars_need_the_whole_app():
	assert _calendar_items('list_tasks') == [('calendar', None)]
	assert _calendar_items('find_free_time_slot_in_calendar', participants=['bob']) == [('calendar', None)]


def test_calendar_search_is_checked_by_the_calendars_it_searches():
	calendars = [
		CalendarCollection('Personal', '/remote.php/dav/calendars/alice/personal/'),
		CalendarCollection('Team plans', '/remote.php/dav/calendars/alice/team%20plans/'),
	]
	nc = markers._FakeNextcloudApp()
	with patch.object(calendar_advanced_search, '_list_event_calendars', AsyncMock(return_value=(calendars, 0))):
		# matched like the search matches them, names it does not know are not searched
		assert _items(calendar_advanced_search, nc, 'search_calendar_events', range_start='2026-01-01T00:00:00Z',
		              range_end='2026-02-01T00:00:00Z', calendar_names=['personal', 'Nope']) == [
			('calendar', 'calendar:personal'),
		]
		assert _items(calendar_advanced_search, nc, 'search_calendar_events', range_start='2026-01-01T00:00:00Z',
		              range_end='2026-02-01T00:00:00Z') == [('calendar', None)]


class _FakeMail(markers._FakeNextcloudApp):
	async def ocs(self, method, path, **kwargs):
		if path.endswith('/account/list'):
			return [{'id': 1}, {'id': 2}]
		if path.endswith('/ocs/mailboxes'):
			return [{'databaseId': 10 * kwargs['json']['accountId'] + 1}]
		if '/message/' in path:
			return {'accountId': 2}
		return await super().ocs(method, path, **kwargs)


def test_mail_is_checked_by_its_account():
	nc = _FakeMail()
	assert _items(mail, nc, 'send_email', subject='s', body='b', account_id=1, from_email='a@x', to_emails=['b@x']) == [
		('mail', 'account:1'),
	]
	assert _items(mail, nc, 'list_mails', folder_id=21) == [('mail', 'account:2')]
	assert _items(mail, nc, 'get_mail', message_id=5) == [('mail', 'account:2')]
	assert _items(mail, nc, 'get_mail_folder_list', account_id=1) == []


def test_an_unknown_mail_folder_is_never_in_scope():
	try:
		_items(mail, _FakeMail(), 'list_mails', folder_id=99)
	except ScopeCheckError:
		return
	raise AssertionError('a folder of no account must not be let through')


def test_shares_are_checked_by_the_file_they_share():
	class FakeShares(markers._FakeNextcloudApp):
		async def ocs(self, method, path, **kwargs):
			if '/shares/5' in path:
				return [{'id': 5, 'file_source': 77}]
			return await super().ocs(method, path, **kwargs)

	nc = FakeShares()
	assert _items(shares, nc, 'delete_share', share_id=5) == [('files', 'file:77')]
	assert _items(shares, nc, 'share_with_user', path='/A', share_with='bob') == [('files', 'path:/A')]
	# the shares of all files
	assert _items(shares, nc, 'list_shares') == [('files', None)]


def test_table_rows_and_columns_are_checked_by_their_table():
	tools = tables_fakes._tools()

	def items(name, **args):
		return asyncio.run(get_scope_items(tools[name], args, None))

	assert items('list_rows', table_id=1) == [('tables', 'table:1')]
	assert items('update_row', row_id=42, data='{}') == [('tables', 'table:2')]
	assert items('delete_column', column_id=7) == [('tables', 'table:1')]
	assert items('list_tables') == []
	assert items('create_table', title='x') == [('tables', NEW_ITEM)]


def test_images_are_checked_the_way_the_tool_reads_them():
	nc = markers._FakeNextcloudApp()
	assert _items(image_edit, nc, 'edit_image', images=['12', 'https://cloud.test/f/13', '/Photos/cat.jpg'], prompt='p') == [
		('files', 'file:12'), ('files', 'file:13'), ('files', 'path:/Photos/cat.jpg'),
	]


def test_context_chat_is_checked_by_what_it_searches():
	nc = markers._FakeNextcloudApp()
	providers = [SimpleNamespace(id='files__default'), SimpleNamespace(id='mail__messages')]
	with patch.object(context_chat, 'get_context_chat_providers', AsyncMock(return_value=providers)):
		assert _items(context_chat, nc, 'ask_context_chat', question='q', scope_type='source',
		              scope_list=['files__default: 12', 'mail__messages: 3']) == [('files', 'file:12'), ('mail', None)]
		assert _items(context_chat, nc, 'ask_context_chat', question='q', scope_type='provider',
		              scope_list=['mail__messages']) == [('mail', None)]
		# without a scope it searches every provider
		assert _items(context_chat, nc, 'search_context_chat', prompt='q') == [('files', None), ('mail', None)]


def test_unified_search_needs_the_whole_app_of_its_provider():
	class FakeSearch(markers._FakeNextcloudApp):
		async def ocs(self, method, path, **kwargs):
			if path == '/ocs/v2.php/search/providers':
				return [
					{'id': 'talk-conversations', 'name': 'Talk', 'filters': {}},
					{'id': 'users', 'name': 'Users', 'filters': {}},
					{'id': 'some-app', 'name': 'Some app', 'filters': {}},
				]
			return await super().ocs(method, path, **kwargs)

	nc = FakeSearch()
	assert _items(search, nc, 'search_talk-conversations', search_query={'term': 'x'}) == [('spreed', None)]
	assert _items(search, nc, 'search_users', search_query={'term': 'x'}) == []
	# a provider nobody mapped is an app of its own
	assert _items(search, nc, 'search_some-app', search_query={'term': 'x'}) == [('some_app', None)]


def test_generated_api_tools_need_the_whole_app_they_call():
	tool = openapi.make_tool(markers._FakeNextcloudApp(), '', openapi_fakes._operations()['notes_note_get'], 'notes')
	assert asyncio.run(get_scope_items(tool, {}, 'openapi')) == [('notes', None)]


def test_sharing_a_file_with_a_team_needs_the_file_too():
	nc = markers._FakeNextcloudApp()
	assert _items(circles, nc, 'share_with_circle', path='/Other/notes.md', circle_id='c1') == [
		('circles', None), ('files', 'path:/Other/notes.md'),
	]


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
