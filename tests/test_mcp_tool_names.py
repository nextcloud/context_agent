# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in MCP tool-name length capping, collision reservation, and dispatch."""
import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastmcp import Client, FastMCP  # noqa: E402
from langchain_core.tools import StructuredTool, tool  # noqa: E402

import ex_app.lib.mcp_server as mcp_server  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, impulse, read_only  # noqa: E402
from ex_app.lib.mcp_server import (  # noqa: E402
	CANONICAL_NAME_META_KEY,
	IMPULSE_META_KEY,
	format_mcp_tool_name,
	register_tools,
)

CLIENT_TOOL_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
OVERLONG_WEATHER = "get_current_weather_for_coordinates"
OVERLONG_TRANSIT = "get_public_transport_route_for_coordinates"
OVERLONG_OPENAPI = "example_app_list_very_long_operation_identifier"


@tool
@impulse(ImpulseRadius.SELF)
@read_only
async def list_calendars():
	"""Short tool name."""
	return ["default"]


@tool
@impulse(ImpulseRadius.SELF)
@read_only
async def get_current_weather_for_coordinates(lat: str, lon: str):
	"""Overlong 35-char tool name."""
	return {"lat": lat, "lon": lon}


@tool
@impulse(ImpulseRadius.SELF)
@read_only
async def get_public_transport_route_for_coordinates(origin_lat: str):
	"""Overlong 42-char tool name."""
	return {"origin_lat": origin_lat}


@tool("same_very_long_prefix_for_collision_check_alpha")
@impulse(ImpulseRadius.SELF)
@read_only
async def collision_alpha():
	"""First colliding prefix."""
	return "alpha"


@tool("same_very_long_prefix_for_collision_check_betaa")
@impulse(ImpulseRadius.SELF)
@read_only
async def collision_beta():
	"""Second colliding prefix."""
	return "beta"


async def _openapi_dynamic_action(**tool_args):
	return {"query": tool_args.get("query", "")}


def _make_openapi_tool(name: str) -> StructuredTool:
	return StructuredTool(
		name=name,
		description="Dynamically discovered OpenAPI operation.",
		args_schema={
			"type": "object",
			"properties": {"query": {"type": "string"}},
			"required": ["query"],
		},
		coroutine=_openapi_dynamic_action,
	)


def _make_colliding_short_tool(name: str) -> StructuredTool:
	@tool(name)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def _short_collision():
		"""Short tool whose canonical name matches a generated alias."""
		return "short"

	return _short_collision


async def _list_registered(tools_list, **kwargs):
	server = FastMCP(name="test")
	register_tools(server, tools_list, **kwargs)
	async with Client(server) as client:
		return await client.list_tools()


def test_default_preserves_existing_tool_names(monkeypatch):
	monkeypatch.delenv("MCP_MAX_TOOL_NAME_LEN", raising=False)
	openapi_tool = _make_openapi_tool(OVERLONG_OPENAPI)
	listed = asyncio.run(
		_list_registered(
			(list_calendars, get_current_weather_for_coordinates, get_public_transport_route_for_coordinates, openapi_tool)
		)
	)
	by_name = {t.name: t for t in listed}
	assert set(by_name) == {"list_calendars", OVERLONG_WEATHER, OVERLONG_TRANSIT, OVERLONG_OPENAPI}
	for t in listed:
		assert CANONICAL_NAME_META_KEY not in (t.meta or {})


def test_opt_in_caps_overlong_builtin_and_openapi_tools(monkeypatch):
	monkeypatch.setenv("MCP_MAX_TOOL_NAME_LEN", "32")
	openapi_tool = _make_openapi_tool(OVERLONG_OPENAPI)
	listed = asyncio.run(
		_list_registered(
			(list_calendars, get_current_weather_for_coordinates, get_public_transport_route_for_coordinates, openapi_tool)
		)
	)
	by_name = {t.name: t for t in listed}
	assert "list_calendars" in by_name
	assert CANONICAL_NAME_META_KEY not in (by_name["list_calendars"].meta or {})
	aliased = [t for t in listed if t.name != "list_calendars"]
	assert len(aliased) == 3
	seen_canon = set()
	for t in aliased:
		assert len(t.name) <= 32
		assert CLIENT_TOOL_RE.match("mcp_example-nextcloud-server_" + t.name)
		assert CLIENT_TOOL_RE.match("mcp__example-nextcloud-server__" + t.name)
		assert IMPULSE_META_KEY in (t.meta or {})
		seen_canon.add(t.meta[CANONICAL_NAME_META_KEY])
	assert seen_canon == {OVERLONG_WEATHER, OVERLONG_TRANSIT, OVERLONG_OPENAPI}
	openapi_entry = next(t for t in aliased if t.meta[CANONICAL_NAME_META_KEY] == OVERLONG_OPENAPI)
	assert openapi_entry.inputSchema == {
		"type": "object",
		"properties": {"query": {"type": "string"}},
		"required": ["query"],
	}


def test_canonical_short_name_reserved_before_aliases_in_both_orders():
	colliding_short = format_mcp_tool_name(OVERLONG_WEATHER, 32)
	assert len(colliding_short) <= 32
	short_tool = _make_colliding_short_tool(colliding_short)
	for order in (
		(get_current_weather_for_coordinates, short_tool),
		(short_tool, get_current_weather_for_coordinates),
	):
		listed = asyncio.run(_list_registered(order, max_name_len=32))
		names = [t.name for t in listed]
		assert len(names) == 2 and len(set(names)) == 2
		assert colliding_short in names
		by_name = {t.name: t for t in listed}
		assert CANONICAL_NAME_META_KEY not in (by_name[colliding_short].meta or {})
		long_entry = next(t for t in listed if t.name != colliding_short)
		assert len(long_entry.name) <= 32
		assert re.search(r"_[0-9a-f]{8}$", long_entry.name)
		assert long_entry.meta[CANONICAL_NAME_META_KEY] == OVERLONG_WEATHER

	colliding = asyncio.run(_list_registered((collision_alpha, collision_beta), max_name_len=32))
	cnames = [t.name for t in colliding]
	assert len(cnames) == 2 and len(set(cnames)) == 2
	for name in cnames:
		assert len(name) <= 32


def test_aliased_tools_dispatch_to_canonical_builtin_and_openapi_actions(monkeypatch):
	class _DummyCtx:
		def get_state(self, key):
			return {"state": key}

	openapi_tool = _make_openapi_tool(OVERLONG_OPENAPI)
	exposed = [get_current_weather_for_coordinates, openapi_tool]

	async def _fake_get_exposed(_nc):
		return exposed

	monkeypatch.setattr(mcp_server, "get_context", lambda: _DummyCtx())
	monkeypatch.setattr(mcp_server, "get_exposed_tools", _fake_get_exposed)

	async def _run():
		server = FastMCP(name="test")
		register_tools(server, exposed, max_name_len=32)
		async with Client(server) as client:
			listed = await client.list_tools()
			alias_by_canon = {t.meta[CANONICAL_NAME_META_KEY]: t.name for t in listed}
			weather_res = await client.call_tool(alias_by_canon[OVERLONG_WEATHER], {"lat": "43.6", "lon": "-79.3"})
			openapi_res = await client.call_tool(alias_by_canon[OVERLONG_OPENAPI], {"query": "needle"})
			return weather_res, openapi_res

	weather_res, openapi_res = asyncio.run(_run())
	assert "43.6" in str(weather_res) and "-79.3" in str(weather_res)
	assert "needle" in str(openapi_res)
