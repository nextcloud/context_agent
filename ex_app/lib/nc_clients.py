# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One Nextcloud client per user, shared by all of that user's requests.

Every nc_py_api client owns two connection pools that stay open until they are
closed. Creating a client per MCP message or per task, and never closing it, made
the process grow by a few threads and some memory with every request.

Closing a client at the end of its request is not enough either: get_tools caches
the tools of a user for a while, and their closures keep the client they were built
with. So a client lives as long as its user is active instead. Everybody who needs
one for a user gets the same one, so the cached tools always hold a client that is
still open, and it is closed once nobody has used it for IDLE_TIMEOUT -- together
with the tools cached for it.

A client fetches the capabilities of its user once, when it is created. So that they
do not go stale for a user who never pauses for IDLE_TIMEOUT, a client is replaced
once it is older than MAX_AGE: new requests get a new one, and the old one is closed
as soon as the requests that still hold it are done.
"""
import asyncio
import time
from contextlib import asynccontextmanager

from nc_py_api import AsyncNextcloudApp, NextcloudApp

from ex_app.lib.logger import logger

# How long a client may go unused before it is closed. Longer than the tool cache,
# so an active user keeps their client, and short enough that inactive users do not
# hold connections.
IDLE_TIMEOUT = 10 * 60

# How long a client may live, however busy it is. This is how old the capabilities
# a request sees can get.
MAX_AGE = 60 * 60

# The key of the client that acts as no user, only as the app itself
APP_KEY = ""


class _Entry:
	def __init__(self, nc: AsyncNextcloudApp):
		self.nc = nc
		# A synchronous twin, for libraries that cannot work with the async client
		self.nc_sync: NextcloudApp | None = None
		self.in_use = 0
		self.created = time.monotonic()
		self.last_used = self.created
		self.lock = asyncio.Lock()


_entries: dict[str, _Entry] = {}
# Replaced for being older than MAX_AGE, but still held by a request or not closed yet
_retired: list[_Entry] = []
_creating: dict[str, asyncio.Lock] = {}
# The tasks closing clients, kept so that they are not garbage collected half way
_closing: set[asyncio.Task] = set()


def _key(user_id: str | None) -> str:
	if user_id is None:
		return APP_KEY
	if not user_id:
		# An empty user id would get the client of the app itself
		raise ValueError("A user id must not be empty; pass None for a client without a user")
	return user_id


@asynccontextmanager
async def user_client(user_id: str | None):
	"""The client for user_id, or the app itself if None, for the duration of the block."""
	key = _key(user_id)
	entry = await _acquire(key)
	try:
		yield entry.nc
	finally:
		entry.in_use -= 1
		entry.last_used = time.monotonic()
		# Not awaited: the request does not wait for the clients of other users to close
		_start_closing_idle_clients(IDLE_TIMEOUT, MAX_AGE)


async def _acquire(key: str) -> _Entry:
	entry = _entries.get(key)
	if entry is not None and time.monotonic() - entry.created >= MAX_AGE:
		# Nothing here awaits, so nobody can pick up the old client in between. It is
		# closed once the requests that hold it are done.
		_retired.append(_entries.pop(key))
		_forget_tools(key)
		entry = None
	if entry is None:
		async with _creating.setdefault(key, asyncio.Lock()):
			entry = _entries.get(key)
			if entry is None:
				entry = _Entry(await _new_client(key))
				_entries[key] = entry
	# Counted before anything else can run, so the entry cannot be closed under us
	entry.in_use += 1
	return entry


async def _new_client(key: str) -> AsyncNextcloudApp:
	nc = AsyncNextcloudApp()
	if key != APP_KEY:
		try:
			await nc.set_user(key)
		except BaseException:
			await _close_async(nc)
			raise
	return nc


async def sync_client(nc: AsyncNextcloudApp) -> NextcloudApp:
	"""The synchronous twin of a client from user_client, for the same user.

	It is created on first use and closed together with nc.
	"""
	user_id = await nc.user
	entry = _entries.get(user_id or APP_KEY)
	if entry is None or entry.nc is not nc:
		# A request that started before its client was replaced still holds the old one
		entry = next((retired for retired in _retired if retired.nc is nc), None)
	if entry is None:
		# Not one of ours, so nobody would close a shared twin: the caller gets its own.
		logger.warning("sync_client called with a client that does not come from user_client")
		return await asyncio.to_thread(_new_sync_client, user_id)
	async with entry.lock:
		if entry.nc_sync is None:
			entry.nc_sync = await asyncio.to_thread(_new_sync_client, user_id)
	return entry.nc_sync


def _new_sync_client(user_id: str) -> NextcloudApp:
	nc = NextcloudApp()
	if user_id:
		# Blocking: talks to Nextcloud to fetch the capabilities for the user
		nc.set_user(user_id)
	return nc


def _forget_tools(key: str):
	# Imported here, as the tools import this module
	from ex_app.lib.tools import get_tools

	get_tools.forget(key)


async def close_idle_clients(idle_timeout: float = IDLE_TIMEOUT, max_age: float = MAX_AGE):
	"""Close the clients that nobody is using and that are due, and wait until they are closed.

	Those are the ones nobody has used for idle_timeout, the ones older than max_age,
	and the ones that were already replaced for their age.
	"""
	task = _start_closing_idle_clients(idle_timeout, max_age)
	if task is not None:
		# Shielded, so the closing goes on if the caller is cancelled
		await asyncio.shield(task)


def _start_closing_idle_clients(idle_timeout: float, max_age: float) -> asyncio.Task | None:
	"""Take the clients that are due out of the registry and close them in a task of its own."""
	now = time.monotonic()
	idle = [
		key for key, entry in _entries.items()
		if entry.in_use == 0 and (now - entry.last_used >= idle_timeout or now - entry.created >= max_age)
	]
	closing = [entry for entry in _retired if entry.in_use == 0]
	_retired[:] = [entry for entry in _retired if entry.in_use > 0]
	# Nothing in this loop awaits, so nobody can pick up a client or cache tools for
	# it between taking it out and dropping the tools that hold it.
	for key in idle:
		closing.append(_entries.pop(key))
		_creating.pop(key, None)
		_forget_tools(key)
	if not closing:
		return None
	# These clients are in no list anymore, so nobody else would close them. Closing
	# is its own task, so it neither holds up the request that happens to start it
	# nor stops if that request is cancelled.
	task = asyncio.ensure_future(_close_entries(closing))
	_closing.add(task)
	task.add_done_callback(_closing.discard)
	return task


async def _close_entries(entries: list[_Entry]):
	for entry in entries:
		await _close_entry(entry)


async def _close_entry(entry: _Entry):
	await _close_async(entry.nc)
	if entry.nc_sync is not None:
		await asyncio.to_thread(_close_sync, entry.nc_sync)


def _adapters(nc) -> list:
	# nc_py_api replaces an adapter now and then, so they are looked up when closing
	adapters = []
	for name in ("adapter", "adapter_dav"):
		adapter = getattr(nc._session, name, None)
		if adapter is not None and all(adapter is not seen for seen in adapters):
			adapters.append(adapter)
	return adapters


async def _close_async(nc: AsyncNextcloudApp):
	for adapter in _adapters(nc):
		try:
			await adapter.close()
		except Exception as e:  # noqa
			logger.warning(f"Failed to close a Nextcloud connection pool: {e}")


def _close_sync(nc: NextcloudApp):
	for adapter in _adapters(nc):
		try:
			adapter.close()
		except Exception as e:  # noqa
			logger.warning(f"Failed to close a Nextcloud connection pool: {e}")
