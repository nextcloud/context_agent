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

# The key of the client that acts as no user, only as the app itself
APP_KEY = ""


class _Entry:
	def __init__(self, nc: AsyncNextcloudApp):
		self.nc = nc
		# A synchronous twin, for libraries that cannot work with the async client
		self.nc_sync: NextcloudApp | None = None
		self.in_use = 0
		self.last_used = time.monotonic()
		self.lock = asyncio.Lock()


_entries: dict[str, _Entry] = {}
_creating: dict[str, asyncio.Lock] = {}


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
		await close_idle_clients()


async def _acquire(key: str) -> _Entry:
	entry = _entries.get(key)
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


async def close_idle_clients(idle_timeout: float = IDLE_TIMEOUT):
	"""Close the clients that nobody is using and nobody has used for idle_timeout."""
	# Imported here, as the tools import this module
	from ex_app.lib.tools import get_tools

	now = time.monotonic()
	idle = [
		key for key, entry in _entries.items()
		if entry.in_use == 0 and now - entry.last_used >= idle_timeout
	]
	closing = []
	# Nothing in this loop awaits, so nobody can pick up a client or cache tools for
	# it between taking it out and dropping the tools that hold it.
	for key in idle:
		closing.append(_entries.pop(key))
		_creating.pop(key, None)
		get_tools.forget(key)
	for entry in closing:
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
