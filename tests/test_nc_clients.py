# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lifecycle of the per-user Nextcloud clients in nc_clients.

Run standalone:

	PYTHONPATH=. python tests/test_nc_clients.py

or via pytest when available.
"""
import asyncio
import functools
import gc
import os
import sys
import weakref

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
		nc_clients._retired.clear()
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
			nc_clients._retired.clear()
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
def test_eviction_releases_the_client_from_every_cache():
	# Not get_tools: every other timed_memoize cache holds its client as well
	@tools_module.timed_memoize(60)
	async def cached(nc):
		return "a result"

	async def run():
		async with nc_clients.user_client("alice") as nc:
			await cached(nc)
		await nc_clients.close_idle_clients(idle_timeout=0)
		return weakref.ref(nc)

	evicted = asyncio.run(run())
	_AsyncNc.created.clear()
	gc.collect()
	assert evicted() is None, "a cache kept the client of an evicted user alive"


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


def _age(user, seconds):
	nc_clients._entries[user].created -= seconds


async def _closing_done():
	"""Wait for the clients that a finished request left to be closed in the background."""
	await asyncio.gather(*nc_clients._closing)


@_with_fakes
def test_a_client_past_its_max_age_is_replaced():

	async def run():
		async with nc_clients.user_client("alice") as old:
			pass
		_age("alice", nc_clients.MAX_AGE)
		async with nc_clients.user_client("alice") as new:
			assert new is not old
			assert not new.closed
		# closed by the first request to finish after the replacement
		await _closing_done()
		assert old.closed
		async with nc_clients.user_client("alice") as again:
			assert again is new
		return new

	new = asyncio.run(run())
	assert not new.closed
	assert not nc_clients._retired


@_with_fakes
def test_a_replaced_client_stays_open_for_the_requests_that_hold_it():

	async def run():
		async with nc_clients.user_client("alice") as old:
			twin = await nc_clients.sync_client(old)
			_age("alice", nc_clients.MAX_AGE)
			async with nc_clients.user_client("alice") as new:
				assert new is not old
			# the request of the new client is done, the one of the old client is not
			assert not old.closed and not twin.closed
			# and it still gets its own twin, not a new one that nobody closes
			assert await nc_clients.sync_client(old) is twin
			assert await nc_clients.sync_client(new) is not twin
		await _closing_done()
		assert old.closed and twin.closed
		assert not new.closed
		assert nc_clients._entries["alice"].nc is new

	asyncio.run(run())
	assert not nc_clients._retired
	assert len(_SyncNc.created) == 2


@_with_fakes
def test_an_unused_client_past_its_max_age_is_closed():

	async def run():
		async with nc_clients.user_client("alice") as alice:
			pass
		async with nc_clients.user_client("bob") as bob:
			_age("alice", nc_clients.MAX_AGE)
			_age("bob", nc_clients.MAX_AGE)
		await _closing_done()
		return alice, bob

	alice, bob = asyncio.run(run())
	assert alice.closed and bob.closed
	assert not nc_clients._entries


@_with_fakes
def test_cached_tools_are_only_served_to_the_client_they_were_built_with():
	built_with = []

	async def fake_get_tools(nc):
		built_with.append(nc)
		return [nc]

	cached = tools_module.timed_memoize(60)(fake_get_tools)
	tools_module.get_tools = cached
	try:
		async def run():
			async with nc_clients.user_client("alice") as old:
				_age("alice", nc_clients.MAX_AGE)
				async with nc_clients.user_client("alice") as new:
					# the request still holding the old client caches its tools last
					assert await cached(new) == [new]
					assert await cached(old) == [old]
					assert await cached(new) == [new]
					assert await cached(new) == [new]
			await _closing_done()
			return old, new

		old, new = asyncio.run(run())
	finally:
		tools_module.get_tools = get_tools
	assert built_with == [new, old, new]
	assert old.closed and not new.closed


@_with_fakes
def test_clients_are_closed_even_if_the_request_closing_them_is_cancelled():

	async def run():
		async with nc_clients.user_client("alice") as alice:
			pass
		async with nc_clients.user_client("bob") as bob:
			pass
		started, proceed = asyncio.Event(), asyncio.Event()
		close = alice._session.adapter.close

		async def slow_close():
			started.set()
			await proceed.wait()
			await close()

		alice._session.adapter.close = slow_close
		closing = asyncio.ensure_future(nc_clients.close_idle_clients(idle_timeout=0))
		await started.wait()
		closing.cancel()
		try:
			await closing
		except asyncio.CancelledError:
			pass
		else:
			raise AssertionError("the cancellation was swallowed")
		assert not alice.closed and not bob.closed
		proceed.set()
		await asyncio.gather(*nc_clients._closing)
		return alice, bob

	alice, bob = asyncio.run(run())
	assert alice.closed and bob.closed
	assert not nc_clients._closing


@_with_fakes
def test_a_request_does_not_wait_for_the_clients_it_leaves_to_be_closed():

	async def run():
		async with nc_clients.user_client("alice") as alice:
			pass
		proceed = asyncio.Event()
		close = alice._session.adapter.close

		async def slow_close():
			await proceed.wait()
			await close()

		alice._session.adapter.close = slow_close
		async with nc_clients.user_client("bob") as bob:
			# alice is due when the request of bob ends
			_age("alice", nc_clients.MAX_AGE)
		# the request of bob is done, although alice is still being closed
		assert not alice.closed
		assert "alice" not in nc_clients._entries
		proceed.set()
		await _closing_done()
		return alice, bob

	alice, bob = asyncio.run(run())
	assert alice.closed and not bob.closed
	assert not nc_clients._closing


if __name__ == "__main__":
	for name, fn in list(globals().items()):
		if name.startswith("test_") and callable(fn):
			fn()
			print(f"ok  {name}")
