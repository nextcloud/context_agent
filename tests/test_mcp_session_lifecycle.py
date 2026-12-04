# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import unittest
from unittest import mock
from types import SimpleNamespace

from ex_app.lib import mcp_server


class FakeAdapter:
	def __init__(self):
		self.close_count = 0

	async def close(self):
		self.close_count += 1


class FakeNextcloudApp:
	instances = []

	def __init__(self):
		self._session = type("Session", (), {
			"adapter": FakeAdapter(),
			"adapter_dav": FakeAdapter(),
		})()
		self.user = None
		self.__class__.instances.append(self)

	async def set_user(self, user):
		self.user = user


class FakeFastMCPContext:
	def __init__(self):
		self.state = {}

	def set_state(self, key, value):
		self.state[key] = value


class FakeMiddlewareContext:
	def __init__(self):
		self.fastmcp_context = FakeFastMCPContext()


class SessionLifecycleTest(unittest.TestCase):
	def setUp(self):
		FakeNextcloudApp.instances = []
		self.patches = (
			mock.patch.object(mcp_server, "AsyncNextcloudApp", FakeNextcloudApp),
			mock.patch.object(mcp_server, "get_http_headers", return_value={"authorization": "Bearer test"}),
			mock.patch.object(mcp_server, "get_user", return_value="alice"),
		)
		for patch in self.patches:
			patch.start()

	def tearDown(self):
		for patch in reversed(self.patches):
			patch.stop()

	def assert_closed(self, nc):
		self.assertEqual(nc._session.adapter.close_count, 1)
		self.assertEqual(nc._session.adapter_dav.close_count, 1)

	def test_user_auth_closes_request_sessions(self):
		context = FakeMiddlewareContext()

		async def call_next(_context):
			return "ok"

		result = asyncio.run(mcp_server.UserAuthMiddleware().on_message(context, call_next))
		nc = FakeNextcloudApp.instances[0]
		self.assertEqual(result, "ok")
		self.assertIs(context.fastmcp_context.state["nextcloud"], nc)
		self.assertEqual(nc.user, "alice")
		self.assert_closed(nc)

	def test_user_auth_closes_request_sessions_after_error(self):
		context = FakeMiddlewareContext()

		async def call_next(_context):
			raise RuntimeError("tool failed")

		with self.assertRaisesRegex(RuntimeError, "tool failed"):
			asyncio.run(mcp_server.UserAuthMiddleware().on_message(context, call_next))
		self.assert_closed(FakeNextcloudApp.instances[0])

	def test_mcp_tools_use_separate_schema_cache(self):
		tool = object()
		calls = []

		async def get_mcp_tools(nc):
			calls.append(nc)
			return [tool]

		nc = object()
		with mock.patch.object(mcp_server, "get_mcp_tools", get_mcp_tools):
			self.assertEqual(asyncio.run(mcp_server.get_exposed_tools(nc)), [tool])
		self.assertEqual(calls, [nc])

	def test_mcp_tool_rebinds_action_to_request_client(self):
		nc = object()
		calls = []

		async def registered_action(value: str):
			return f"stale:{value}"

		async def current_action(value: str):
			return f"current:{value}"

		async def build_tools_for_module(client, module_name):
			calls.append((client, module_name))
			return [SimpleNamespace(name="read_file", coroutine=current_action)]

		context = SimpleNamespace(get_state=lambda _key: nc)
		wrapper = mcp_server.mcp_tool(registered_action, tool_name="read_file", tool_module="files")
		with (
			mock.patch.object(mcp_server, "get_context", return_value=context),
			mock.patch.object(mcp_server, "build_tools_for_module", build_tools_for_module),
		):
			self.assertEqual(asyncio.run(wrapper("note.md")), "current:note.md")
		self.assertEqual(calls, [(nc, "files")])


if __name__ == "__main__":
	unittest.main()
