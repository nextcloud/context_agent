# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scope of the agent: the apps and container items the user lets it access.

The Assistant app keeps the scope, this module asks it before a tool runs. A tool
declares what it touches with :func:`scoped`, or that it touches nothing the
scope limits with :func:`unscoped`. A tool that creates a container item declares
the app with :func:`new_item_in`. A tool with neither is checked by the app of
its module as a whole; a module nobody mapped counts as an app of its own name.
"""
import contextvars
import re
import time
from functools import wraps
from urllib.parse import quote

from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.decorator import timed_memoize
from ex_app.lib.all_tools.lib.impulse import _run_hook, _tool_action

_SCOPE_HOOK_ATTR = '__scope_hook__'
_UNSCOPED_ATTR = '__unscoped__'

# Seconds a scope answer is reused at most; each agent task and MCP call starts afresh, and so does a grant
SCOPE_CACHE_TTL = 60

AGENT_URL = '/ocs/v2.php/apps/assistant/api/v1/agent'
SCOPE_URL = '/ocs/v2.php/apps/assistant/api/v1/scope'
CREATED_ITEMS_URL = '/ocs/v2.php/apps/assistant/api/v1/agent/created-items'

# The item of a call that creates one. The user can allow just this, which opens none of
# the items the app already has; a whole app in scope covers it too.
NEW_ITEM = 'new'

# The apps the agent creates container items in, the only ones NEW_ITEM can be requested for
NEW_ITEM_APPS = ('deck', 'spreed', 'tables', 'forms', 'collectives')

# The Assistant checks at most this many items per request
MAX_CHECKED_ITEMS = 500

# The app each tool module belongs to, for tools that do not declare their items.
# None: the module touches nothing the scope limits (the web, the agent's own memories).
MODULE_APPS = {
	'files': 'files',
	'shares': 'files',
	'audio2text': 'files',
	'image_edit': 'files',
	'context_chat': 'files',
	'deck': 'deck',
	'talk': 'spreed',
	'calendar': 'calendar',
	'calendar_advanced_search': 'calendar',
	'mail': 'mail',
	'tables': 'tables',
	'forms': 'forms',
	'collectives': 'collectives',
	'cookbook': 'cookbook',
	'bookmarks': 'bookmarks',
	'circles': 'circles',
	'openproject': 'integration_openproject',
	'zammad': 'integration_zammad',
	'mcp': 'mcp',
	'contacts': None,
	'datetime_info': None,
	'duckduckgo': None,
	'web': None,
	'youtube': None,
	'weather': None,
	'openstreetmap': None,
	'here': None,
	'image_gen': None,
	'doc_gen': None,
	'nextcloud_links': None,
	'memory': None,
	'skills': None,
	'assignments': None,
}

# The app of each unified search provider; None: what it finds is not limited by the scope
SEARCH_PROVIDER_APPS = {
	'files': 'files',
	'fulltextsearch': 'files',
	'comments': 'files',
	'systemtags': 'files',
	'deck': 'deck',
	'talk-conversations': 'spreed',
	'talk-message': 'spreed',
	'talk-message-current': 'spreed',
	'calendar': 'calendar',
	'tasks': 'calendar',
	'mail': 'mail',
	'tables': 'tables',
	'forms': 'forms',
	'collectives': 'collectives',
	'collectives-pages': 'collectives',
	'collectives-page-content': 'collectives',
	'cookbook': 'cookbook',
	'bookmarks': 'bookmarks',
	'circles': 'circles',
	'contacts': None,
	'users': None,
	'settings': None,
	'settings_apps': None,
}


def search_provider_item(provider_id: str) -> list[tuple[str, str | None]]:
	"""A search finds anything of its provider's app, so it needs the whole app;
	a provider nobody mapped is an app of its own"""
	provider_id = provider_id.lower()
	app = SEARCH_PROVIDER_APPS.get(provider_id, re.sub(r'[^a-z0-9_]+', '_', provider_id)[:64])
	return [] if app is None else [(app, None)]


class OutOfScopeError(Exception):
	"""A tool call touches items the user did not put into the agent's scope."""

	def __init__(self, items: list[tuple[str, str | None]]):
		self.items = items
		names = ', '.join(describe_item(app, item_id) for app, item_id in items)
		request = "with the same app and item"
		if any(item_id == NEW_ITEM for _, item_id in items):
			request += f' (to create something, with the app and item "{NEW_ITEM}")'
		super().__init__(
			f"Not in the scope the user gave you: {names}. Do not try to reach it with other tools."
			f" If the user asked for it, call request_access {request}, so the user can allow it,"
			" even if they cancelled such a request before;"
			" if request_access is not available, tell the user they can add it in the Assistant settings."
		)


class ScopeCheckError(Exception):
	"""Whether the call is in scope could not be found out, so it does not run."""


def describe_item(app: str, item_id: str | None) -> str:
	if item_id is None:
		return f'the whole app "{app}"'
	if item_id == NEW_ITEM:
		return f'creating new items in app "{app}"'
	return f'{item_id} in app "{app}"'


def scoped(hook):
	"""Declare the scope items a tool call touches.

	The hook takes (a subset of) the tool's parameters, like an impulse hook, and
	returns ``(app, item_id)`` pairs, one or a list of them. ``item_id`` is the ID of
	a container item, e.g. ``'board:12'``, files also take ``'path:/a/b'`` and
	``'file:123'``; None asks for the whole app. It may be async and look items up::

		async def _board_scope(board_id):
			return 'deck', f'board:{board_id}'

		@tool
		@scoped(_board_scope)
		async def list_board_cards(board_id: int): ...

	A hook that raises keeps the call from running, so a lookup that fails never
	opens up an item.
	"""
	def decorator(tool_func):
		setattr(tool_func, _SCOPE_HOOK_ATTR, hook)
		return tool_func
	return decorator


def file_path_item(path: str | None) -> tuple[str, str]:
	"""A file or folder by its path in the user's files; one that does not exist yet
	is checked by the closest folder above it that does"""
	return 'files', 'path:/' + (path or '').strip('/')


def file_id_item(file_id) -> tuple[str, str]:
	return 'files', f'file:{int(file_id)}'


def new_item_in(app: str):
	"""Declare that a tool creates a container item in the app, which it may when the app
	or :data:`NEW_ITEM` is in scope; the tool adds the new item with :func:`add_created_item`::

		@tool
		@new_item_in('deck')
		async def create_board(title: str): ...
	"""
	return scoped(lambda: (app, NEW_ITEM))


def unscoped(tool_func):
	"""Mark a tool as touching nothing the scope limits.

	For tools that only list the containers of an app, so the agent knows what it
	can ask access for, and for tools that reach outside of Nextcloud.
	"""
	setattr(tool_func, _UNSCOPED_ATTR, True)
	return tool_func


async def get_scope_items(tool, tool_args: dict, module: str | None) -> list[tuple[str, str | None]]:
	"""The scope items a call touches; an empty list when the scope does not limit it.

	:raises ScopeCheckError: when the items cannot be found out
	"""
	action = _tool_action(tool)
	if action is not None and getattr(action, _UNSCOPED_ATTR, False):
		return []
	hook = getattr(action, _SCOPE_HOOK_ATTR, None) if action is not None else None
	if hook is None:
		# a module nobody mapped is an app of its own, which the user only has in scope if they added it
		app = MODULE_APPS.get(module, module) if module else None
		if app is None and module not in MODULE_APPS:
			raise ScopeCheckError(f"The tool '{getattr(tool, 'name', tool)}' cannot be checked against the scope of the user")
		return [] if app is None else [(app, None)]
	try:
		items = await _run_hook(hook, tool_args or {})
	except Exception as e:  # noqa: BLE001 - a lookup that fails must not open up an item
		raise ScopeCheckError(f"Could not find out what '{getattr(tool, 'name', tool)}' would access: {e}") from e
	if items is None:
		return []
	if isinstance(items, tuple):
		return [items]
	return list(items)


@timed_memoize(SCOPE_CACHE_TTL)
async def is_scope_supported(nc: AsyncNextcloudApp) -> bool:
	"""Whether the Assistant app keeps a scope; without it every call is allowed, as before.

	:raises ScopeCheckError: when that cannot be found out, so a failed request does not turn the scope off
	"""
	try:
		caps = await nc.capabilities
		return bool((caps.get('assistant') or {}).get('agent_scope', False))
	except Exception as e:  # noqa: BLE001 - only an answer without the capability means no scope
		raise ScopeCheckError(f'Could not find out whether the user limits your scope: {e}') from e


@timed_memoize(SCOPE_CACHE_TTL)
async def get_agent_id(nc: AsyncNextcloudApp) -> int:
	"""The agent of the user; each user has a single one for now"""
	try:
		response = await nc.ocs('GET', AGENT_URL)
		return int(response['agent']['id'])
	except Exception as e:  # noqa: BLE001 - without the agent there is no scope to check against
		raise ScopeCheckError(f'Could not get the agent of the user: {e}') from e


# The files attached to the message the current task answers: the user handed them over,
# so they are in scope for this task. Set per task, as tasks of different users run concurrently.
attached_file_ids: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar('attached_file_ids', default=())

# (user, agent, app, item, attached files) -> (time, in scope)
_scope_cache: dict[tuple[str, int, str, str | None], tuple[float, bool]] = {}


def forget_scope(user_id: str) -> None:
	"""Drop the cached answers of a user, e.g. after they granted access."""
	for key in [key for key in _scope_cache if key[0] == user_id]:
		_scope_cache.pop(key, None)


async def is_in_scope(nc: AsyncNextcloudApp, agent_id: int, app: str, item_id: str | None) -> bool:
	user_id = await nc.user
	attached = attached_file_ids.get() if app == 'files' else ()
	key = (user_id, agent_id, app, item_id, attached)
	cached = _scope_cache.get(key)
	now = time.time()
	if cached is not None and now - cached[0] < SCOPE_CACHE_TTL:
		return cached[1]
	url = f'{SCOPE_URL}/{agent_id}/{quote(app, safe="")}'
	if item_id is not None:
		# the route takes slashes in item IDs ("path:/a/b") as they are
		url += '/' + quote(item_id, safe='/:')
	params = {'attachedFileIds': ','.join(str(file_id) for file_id in attached)} if attached else None
	try:
		response = await nc.ocs('GET', url, params=params)
	except Exception as e:  # noqa: BLE001 - an unanswered check keeps the call from running
		raise ScopeCheckError(f'Could not check the scope of the user: {e}') from e
	in_scope = bool(response.get('inScope', False))
	_scope_cache[key] = (now, in_scope)
	return in_scope


async def find_out_of_scope(nc: AsyncNextcloudApp, tool, tool_args: dict, module: str | None) -> list[tuple[str, str | None]]:
	"""The items of a call that are not in scope; empty when it may run.

	:raises ScopeCheckError: when that cannot be found out
	"""
	if not await is_scope_supported(nc):
		return []
	items = await get_scope_items(tool, tool_args, module)
	if not items:
		return []
	agent_id = await get_agent_id(nc)
	return [(app, item_id) for app, item_id in items if not await is_in_scope(nc, agent_id, app, item_id)]


async def add_created_item(nc: AsyncNextcloudApp, app: str, item_id: str) -> None:
	"""Put an item a tool just created into the user's scope, so the agent can go on using it.

	Only called by the code of the create tools with the ID the app answered with, never
	on the model's word. The item exists either way, so a failure here only costs the agent
	a request for access later.
	"""
	try:
		if not await is_scope_supported(nc):
			return
		await nc.ocs('POST', CREATED_ITEMS_URL, json={'app': app, 'itemId': item_id})
	except Exception as e:  # noqa: BLE001 - the item was created, this only saves a later question
		print(f'Could not add the new item {item_id} of {app} to the scope: {e!r}')
	forget_scope(await nc.user)


async def filter_items_in_scope(nc: AsyncNextcloudApp, items: list[tuple[str, str | None]]) -> set[tuple[str, str | None]]:
	"""The items among these that are in scope, for tools that list more than the agent may read.

	:raises ScopeCheckError: when that cannot be found out
	"""
	distinct = list(dict.fromkeys(items))
	if not distinct or not await is_scope_supported(nc):
		return set(distinct)
	url = f'{AGENT_URL}/{await get_agent_id(nc)}/scope-checks'
	in_scope = set()
	for start in range(0, len(distinct), MAX_CHECKED_ITEMS):
		chunk = distinct[start:start + MAX_CHECKED_ITEMS]
		try:
			response = await nc.ocs('POST', url, json={
				'items': [{'app': app, 'itemId': item_id} for app, item_id in chunk],
				'attachedFileIds': list(attached_file_ids.get()),
			})
			answers = response['inScope']
		except Exception as e:  # noqa: BLE001 - an unanswered check opens nothing up
			raise ScopeCheckError(f'Could not check the scope of the user: {e}') from e
		if len(answers) != len(chunk):
			raise ScopeCheckError('Could not check the scope of the user: some items were not answered')
		in_scope.update(item for item, answer in zip(chunk, answers) if answer)
	return in_scope


async def get_single_files_in_scope(nc: AsyncNextcloudApp) -> set[str]:
	"""The paths of the files the user put into the scope on their own, relative to their files.

	:raises ScopeCheckError: when they cannot be found out
	"""
	try:
		scope = await nc.ocs('GET', f'{SCOPE_URL}/{await get_agent_id(nc)}')
		return {
			entry['name'].strip('/') for entry in scope['entries']
			if entry['app'] == 'files' and (entry['itemId'] or '').startswith('file:') and entry['name']
		}
	except ScopeCheckError:
		raise
	except Exception as e:  # noqa: BLE001 - an unanswered request opens nothing up
		raise ScopeCheckError(f'Could not get the scope of the user: {e}') from e


async def filter_files_in_scope(nc: AsyncNextcloudApp, paths: list[str]) -> set[str]:
	"""The files among these paths, relative to the user's files, that are in scope.
	A folder covers everything below it, so one check per folder decides for its files;
	only for the others it matters which files the user added on their own.

	:raises ScopeCheckError: when that cannot be found out
	"""
	folders = {path: file_path_item(path.rstrip('/').rpartition('/')[0]) for path in paths}
	folders_in_scope = await filter_items_in_scope(nc, list(folders.values()))
	in_scope = {path for path, folder in folders.items() if folder in folders_in_scope}
	if len(in_scope) < len(folders):
		in_scope |= folders.keys() & await get_single_files_in_scope(nc)
	return in_scope


def add_scope_check(nc: AsyncNextcloudApp, tool, module: str | None) -> None:
	"""Make a tool refuse calls outside the scope, wherever it is called from.

	The graph turns such calls away before they reach a tool, this is the last line
	for the calls that do not go through it, like those of MCP clients.
	"""
	action = getattr(tool, 'coroutine', None)
	if action is None or getattr(action, '__scope_checked__', False):
		return

	@wraps(action)
	async def checked(*args, **kwargs):
		out_of_scope = await find_out_of_scope(nc, tool, kwargs, module)
		if out_of_scope:
			raise OutOfScopeError(out_of_scope)
		return await action(*args, **kwargs)

	checked.__scope_checked__ = True
	tool.coroutine = checked


REQUEST_ACCESS_TOOL_NAME = 'request_access'

# the forms the Assistant accepts an app and an item in
_APP_RE = re.compile(r'^[a-z0-9_]{1,64}$')
_ITEM_RE = re.compile(r'^(path:.+|[a-z_]+:.{1,240})$', re.DOTALL)


def _requested_item(app, item=None):
	"""Turn a request for an item the model made up away before the user is asked about it"""
	if item == NEW_ITEM and app in NEW_ITEM_APPS:
		return []
	if not isinstance(app, str) or _APP_RE.match(app) is None or (item is not None and (not isinstance(item, str) or _ITEM_RE.match(item) is None)):
		raise ValueError(
			'request_access takes the app and the item exactly as a tool named them when it refused a call,'
			' e.g. app "deck" and item "board:12". Call the tool you need first.'
		)
	if app == 'files' and item is not None and not item.startswith(('path:', 'file:', 'folder:')):
		raise ValueError('A file or folder is named as "path:/a/b", "file:<file ID>" or "folder:<folder ID>".')
	return []


def make_request_access_tool(nc: AsyncNextcloudApp):
	"""The tool to ask the user for access to something outside the scope.

	It is always confirmed: the user's approval is what grants the access, the
	Assistant adds the item to the scope before it lets the agent continue. Run
	afterwards, the tool only finds out whether that happened.
	"""
	from langchain_core.tools import tool

	from ex_app.lib.all_tools.lib.impulse import (
		ImpulseRadius,
		Reversibility,
		always_confirm,
		confirmation_display,
		impulse,
		item_count,
		reversibility,
	)

	from ex_app.lib.all_tools.lib.files import get_file_id_by_path

	async def requested_item(app, item=None):
		"""The Assistant grants no path that does not exist, so the model has to find the file first"""
		_requested_item(app, item)
		if app == 'files' and item is not None and item.startswith('path:') and item[5:].strip('/'):
			try:
				# the Assistant takes the path literally
				await get_file_id_by_path(nc, item[5:], try_decoded=False)
			except Exception as e:
				raise ValueError(
					f'There is no {item[5:]!r} in the user\'s files. Find it with find_file_by_name first,'
					' then ask for the path it has. To create it, ask for the folder it goes into.'
				) from e
		return []

	@tool
	@impulse(ImpulseRadius.SELF)
	# the user can take the access back in the Assistant settings
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@always_confirm
	# the Assistant names what the user grants, the app and item IDs are only details
	@confirmation_display(highlight=('reason',))
	@scoped(requested_item)
	async def request_access(app: str, reason: str, item: str | None = None):
		"""Ask the user to let you access an app, or an item of it, that is outside your scope.
		Only for what the user asked you to work with, after a tool told you it is not in your scope.
		:param app: the app as named by that tool, e.g. "deck", "spreed" or "files"
		:param reason: one short sentence telling the user why you need it
		:param item: the item as named by that tool, e.g. "board:12" or "path:/Projects/plan.md"; "new" to only create new items in the app; leave it out for the whole app
		"""
		forget_scope(await nc.user)
		if await is_in_scope(nc, await get_agent_id(nc), app, item):
			return f'The user gave you access to {describe_item(app, item)}. Go on with what you were doing.'
		return f'The user did not give you access to {describe_item(app, item)}. Do not ask for it again unless the user tells you to.'

	return request_access
