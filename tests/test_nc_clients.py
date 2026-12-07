# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lifecycle of the per-user Nextcloud clients in nc_clients.

Run standalone:

	PYTHONPATH=. python tests/test_nc_clients.py

or via pytest when available.
"""
import asyncio
import functools
import os
import sys

os.environ.setdefault("APP_ID", "context_agent")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "9081")
os.environ.setdefault("APP_SECRET", "test-secret")
os.environ.setdefault("APP_VERSION", "2.10.0")
os.environ.setdefault("NEXTCLOUD_URL", "http://127.0.0.1:8080")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib import nc_clients  # noqa: E402
from ex_app.lib import tools as tools_module  # noqa: E402
from ex_app.lib.tools import get_tools  # noqa: E402


class _Adapter:
	def __init__(self):
		self.closed = 0

	async def close(self):
		self.closed += 1


class _SyncAdapter:
	def __init__(self):
		self.closed = 0

	def close(self):
		self.closed += 1


class _Session:
	def __init__(self, adapter_type):
		self.adapter = adapter_type()
		self.adapter_dav = adapter_type()
		self._user = ""


class _AsyncNc:
	created = []
	fail_for = set()

	def __init__(self):
		self._session = _Session(_Adapter)
		self.set_user_calls = 0
		_AsyncNc.created.append(self)

	async def set_user(self, user):
		self.set_user_calls += 1
		await asyncio.sleep(0)
		if user in _AsyncNc.fail_for:
			raise RuntimeError("no such user")
		self._session._user = user

	@property
	def user(self):
		async def user():
			return self._session._user
		return user()

	@property
	def closed(self):
		return self._session.adapter.closed == 1 and self._session.adapter_dav.closed == 1


class _SyncNc:
	created = []

	def __init__(self):
		self._session = _Session(_SyncAdapter)
		_SyncNc.created.append(self)

	def set_user(self, user):
		self._session._user = user

	@property
	def closed(self):
		return self._session.adapter.closed == 1 and self._session.adapter_dav.closed == 1


def _with_fakes(test):
	"""Run test with fake clients and an empty registry, and put both back afterwards."""
	@functools.wraps(test)
	def run():
		originals = nc_clients.AsyncNextcloudApp, nc_clients.NextcloudApp
		nc_clients._entries.clear()
		nc_clients._creating.clear()
		_AsyncNc.created.clear()
		_AsyncNc.fail_for.clear()
		_SyncNc.created.clear()
		nc_clients.AsyncNextcloudApp, nc_clients.NextcloudApp = _AsyncNc, _SyncNc
		try:
			test()
		finally:
			nc_clients.AsyncNextcloudApp, nc_clients.NextcloudApp = originals
			nc_clients._entries.clear()
			nc_clients._creating.clear()
	return run


@_with_fakes
def test_a_user_gets_one_client():

	async def use(user):
		async with nc_clients.user_client(user) as nc:
			await asyncio.sleep(0)
			return nc

	async def run():
		concurrent = await asyncio.gather(*(use("alice") for _ in range(5)))
		later = await use("alice")
		bob = await use("bob")
		return concurrent, later, bob

	concurrent, later, bob = asyncio.run(run())
	assert all(nc is later for nc in concurrent)
	assert bob is not later
	assert len(_AsyncNc.created) == 2
	assert later.set_user_calls == 1
	assert not later.closed and not bob.closed


@_with_fakes
def test_no_user_gets_the_app_client_and_an_empty_user_is_refused():

	async def run():
		async with nc_clients.user_client(None) as nc:
			assert await nc.user == ""
			assert nc.set_user_calls == 0
		try:
			async with nc_clients.user_client(""):
				pass
		except ValueError:
			return
		raise AssertionError("an empty user id got a client")

	asyncio.run(run())


@_with_fakes
def test_idle_clients_are_closed_and_their_tools_forgotten():

	async def run():
		async with nc_clients.user_client("alice") as alice:
			pass
		async with nc_clients.user_client("bob") as bob:
			# alice is idle, bob is in use: only alice goes
			await nc_clients.close_idle_clients(idle_timeout=0)
			assert alice.closed
			assert not bob.closed
		async with nc_clients.user_client("alice") as alice_again:
			pass
		return alice, alice_again

	alice, alice_again = asyncio.run(run())
	assert alice_again is not alice
	assert not alice_again.closed


@_with_fakes
def test_eviction_drops_the_tools_cached_for_the_client():
	built_with = []

	async def fake_get_tools(nc):
		built_with.append(nc)
		return []

	# get_tools is cached per user; count how often its body runs
	cached = tools_module.timed_memoize(60)(fake_get_tools)
	tools_module.get_tools = cached
	try:
		async def run():
			async with nc_clients.user_client("alice") as nc:
				await cached(nc)
				await cached(nc)
			await nc_clients.close_idle_clients(idle_timeout=0)
			async with nc_clients.user_client("alice") as nc2:
				await cached(nc2)
			return nc, nc2

		nc, nc2 = asyncio.run(run())
	finally:
		tools_module.get_tools = get_tools
	assert built_with == [nc, nc2], "tools bound to a closed client survived its eviction"


@_with_fakes
def test_a_failed_login_closes_the_client_and_is_not_kept():
	_AsyncNc.fail_for.add("mallory")

	async def run():
		try:
			async with nc_clients.user_client("mallory"):
				pass
		except RuntimeError:
			pass
		else:
			raise AssertionError("set_user failure was swallowed")

	asyncio.run(run())
	assert _AsyncNc.created[0].closed
	assert "mallory" not in nc_clients._entries


@_with_fakes
def test_the_sync_twin_is_shared_and_closed_with_its_client():

	async def run():
		async with nc_clients.user_client("alice") as nc:
			first, second = await asyncio.gather(nc_clients.sync_client(nc), nc_clients.sync_client(nc))
		await nc_clients.close_idle_clients(idle_timeout=0)
		return nc, first, second

	nc, first, second = asyncio.run(run())
	assert first is second
	assert len(_SyncNc.created) == 1
	assert first._session._user == "alice"
	assert nc.closed and first.closed


if __name__ == "__main__":
	for name, fn in list(globals().items()):
		if name.startswith("test_") and callable(fn):
			fn()
			print(f"ok  {name}")
