# SPDX-FileCopyrightText: 2024 LangChain, Inc.
# SPDX-License-Identifier: MIT
import hashlib
import os
import re
import time
import asyncio
import inspect
from functools import wraps

from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import Middleware, MiddlewareContext, CallNext
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools import FunctionTool, Tool
from langchain_core.tools.base import _get_runnable_config_param
from mcp import types as mt
from ex_app.lib.all_tools.lib.impulse import StaticClassification, static_classification
from ex_app.lib.mcp_auth import USER_SCOPE_KEY
from ex_app.lib.nc_clients import user_client
from ex_app.lib.tools import TOOL_MODULE_METADATA_KEY, get_tools


class UserAuthMiddleware(Middleware):
	async def on_message(self, context: MiddlewareContext, call_next):
		# MCPAuthGate checked the login. Fails if it was not in front of us.
		user = get_http_request().scope.get(USER_SCOPE_KEY)
		if not user:
			raise Exception("The request was not authenticated")
		# The client is shared by all requests of the user and closed once they stop
		# coming; see nc_clients
		async with user_client(user) as nc:
			context.fastmcp_context.set_state("nextcloud", nc)
			return await call_next(context)


LAST_MCP_TOOL_UPDATE = 0

# Modules in all_tools whose tools are not exposed on the MCP server. The tools of
# the configured MCP servers are only proxied by us; clients can talk to those
# servers directly, and we would end up serving ourselves if pointed at our own endpoint.
EXCLUDED_TOOL_MODULES = {"mcp"}


def is_exposed(tool) -> bool:
	return (getattr(tool, "metadata", None) or {}).get(TOOL_MODULE_METADATA_KEY) not in EXCLUDED_TOOL_MODULES


async def get_exposed_tools(nc):
	return [tool for tool in await get_tools(nc) if is_exposed(tool)]


class ToolListMiddleware(Middleware):
	def __init__(self, mcp):
		self.mcp = mcp

	async def on_message(
			self,
			context: MiddlewareContext[mt.ListToolsRequest],
			call_next: CallNext[mt.ListToolsRequest, list[Tool]],
	) -> list[Tool]:
		global LAST_MCP_TOOL_UPDATE
		if LAST_MCP_TOOL_UPDATE + 60 < time.time():
			nc_tools = await get_exposed_tools(context.fastmcp_context.get_state("nextcloud"))
			tools = await self.mcp.get_tools()
			if LAST_MCP_TOOL_UPDATE + 60 < time.time():
				for tool in tools.keys():
					self.mcp.remove_tool(tool)
				register_tools(self.mcp, nc_tools)
				LAST_MCP_TOOL_UPDATE = time.time()
		return await call_next(context)


def _explicit_parameters(tool) -> dict | None:
	"""Return a LangChain tool's declared JSON input schema, when available."""
	schema = getattr(tool, "args_schema", None)
	if isinstance(schema, dict):
		return schema
	if hasattr(schema, "model_json_schema"):
		return schema.model_json_schema()
	return None


# Disabled by default to preserve existing exposed tool names. Clients that
# prepend a server prefix under a 64-char provider cap can opt in via env var.
DEFAULT_MCP_MAX_TOOL_NAME_LEN = 0
MIN_MCP_TOOL_NAME_LEN = 12
MAX_MCP_ALIAS_SALTS = 64
CANONICAL_NAME_META_KEY = "com.nextcloud/canonical_name"
_MCP_TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def resolve_mcp_max_tool_name_len() -> int:
	"""Return max exposed MCP tool-name length from MCP_MAX_TOOL_NAME_LEN (0 disables)."""
	raw = os.environ.get("MCP_MAX_TOOL_NAME_LEN", "").strip()
	if not raw:
		return DEFAULT_MCP_MAX_TOOL_NAME_LEN
	try:
		value = int(raw, 10)
	except ValueError:
		return DEFAULT_MCP_MAX_TOOL_NAME_LEN
	if value <= 0:
		return 0
	return max(value, MIN_MCP_TOOL_NAME_LEN)


def _is_valid_short_tool_name(name: str, cap: int) -> bool:
	return 0 < len(name) <= cap and bool(_MCP_TOOL_NAME_RE.match(name))


def _hashed_mcp_tool_name(name: str, cap: int, hash_len: int = 6, salt: str = "") -> str:
	if not isinstance(name, str) or not name:
		raise ValueError("Tool name must be a non-empty string")
	if cap < MIN_MCP_TOOL_NAME_LEN or not (6 <= hash_len <= 8):
		raise ValueError("Invalid MCP tool-name alias bounds")
	cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", name).strip("_-")
	digest = hashlib.sha256(f"{name}{salt}".encode()).hexdigest()[:hash_len]
	budget = cap - hash_len - 1
	prefix = cleaned[:budget].rstrip("_-") or "tool"
	return f"{prefix}_{digest}"


def format_mcp_tool_name(name: str, max_len: int, hash_len: int = 6) -> str:
	"""Deterministically shorten or sanitize an MCP tool name when max_len > 0."""
	if max_len <= 0:
		return name
	cap = max(max_len, MIN_MCP_TOOL_NAME_LEN)
	if _is_valid_short_tool_name(name, cap):
		return name
	return _hashed_mcp_tool_name(name, cap, hash_len)


def _canonical_tool_name(tool) -> str | None:
	tool_action = getattr(tool, "coroutine", None) or getattr(tool, "func", None)
	if tool_action is None:
		return None
	return getattr(tool, "name", None) or getattr(tool_action, "__name__", None)


def _choose_exposed_name(
		canonical_name: str | None,
		cap: int,
		seen_names: set[str] | None,
		emitted_canonical: set[str] | None = None,
) -> str | None:
	if not canonical_name or cap <= 0:
		if canonical_name and seen_names is not None:
			seen_names.add(canonical_name)
		return canonical_name
	if _is_valid_short_tool_name(canonical_name, cap) and (
			emitted_canonical is None or canonical_name not in emitted_canonical
	):
		if emitted_canonical is not None:
			emitted_canonical.add(canonical_name)
		if seen_names is not None:
			seen_names.add(canonical_name)
		return canonical_name
	attempts = [(6, ""), (8, "")] + [(8, f":{idx}") for idx in range(1, MAX_MCP_ALIAS_SALTS + 1)]
	chosen = _hashed_mcp_tool_name(canonical_name, cap, 8, ":overflow")
	for hash_len, salt in attempts:
		candidate = _hashed_mcp_tool_name(canonical_name, cap, hash_len, salt)
		if seen_names is None or candidate not in seen_names:
			chosen = candidate
			break
	if seen_names is not None:
		seen_names.add(chosen)
	return chosen


def register_tools(mcp, tools, *, max_name_len: int | None = None) -> None:
	"""Register a batch of tools, reserving valid canonical short names before aliasing."""
	cap = resolve_mcp_max_tool_name_len() if max_name_len is None else (
		max(max_name_len, MIN_MCP_TOOL_NAME_LEN) if max_name_len > 0 else 0
	)
	seen_names: set[str] = set()
	emitted_canonical: set[str] = set()
	if cap > 0:
		for tool in tools:
			name = _canonical_tool_name(tool)
			if isinstance(name, str) and _is_valid_short_tool_name(name, cap):
				seen_names.add(name)
	for tool in tools:
		register_tool(mcp, tool, max_name_len=cap, seen_names=seen_names, _emitted_canonical=emitted_canonical)


def register_tool(
		mcp,
		tool,
		*,
		max_name_len: int | None = None,
		seen_names: set[str] | None = None,
		_emitted_canonical: set[str] | None = None,
):
	"""Expose a LangChain tool on the MCP server, with the hints its markers allow."""
	tool_action = getattr(tool, "coroutine", None) or getattr(tool, "func", None)
	if tool_action is None:
		return
	canonical_name = getattr(tool, "name", None) or getattr(tool_action, "__name__", None)
	raw_cap = resolve_mcp_max_tool_name_len() if max_name_len is None else max_name_len
	cap = max(raw_cap, MIN_MCP_TOOL_NAME_LEN) if raw_cap > 0 else 0
	exposed_name = _choose_exposed_name(canonical_name, cap, seen_names, _emitted_canonical)
	classification = static_classification(tool)
	annotations = tool_annotations(classification)
	meta = {IMPULSE_META_KEY: impulse_meta(classification)}
	if canonical_name and exposed_name and exposed_name != canonical_name:
		meta[CANONICAL_NAME_META_KEY] = canonical_name
	wrapped = mcp_tool(tool_action, tool_name=canonical_name or None)
	parameters = _explicit_parameters(tool)
	if parameters is not None and any(
			parameter.kind is inspect.Parameter.VAR_KEYWORD
			for parameter in inspect.signature(wrapped).parameters.values()
	):
		mcp.add_tool(FunctionTool(
			name=exposed_name or tool_action.__name__,
			description=getattr(tool, "description", None),
			parameters=parameters,
			annotations=annotations,
			meta=meta,
			fn=wrapped,
		))
		return
	mcp.tool(
		name=exposed_name or None,
		annotations=annotations,
		meta=meta,
	)(wrapped)

# Where the full classification goes in a tool's _meta, for clients that know
# what to make of it. The standard hints below can only carry part of it.
IMPULSE_META_KEY = "com.nextcloud/impulse"

# What a field of the classification is shown as when it depends on the arguments.
DYNAMIC = "dynamic"


def tool_annotations(classification: StaticClassification) -> mt.ToolAnnotations:
	"""The MCP hints a tool can honestly give before it is called.

	A hint is only set when it holds for every call; otherwise it is left out and
	the client assumes the worst, which is what the spec defaults to. The radius
	has no standard hint -- openWorldHint is about whether the tool talks to the
	outside world (a web search does), not who gains access to the user's data --
	so it only goes into the _meta.
	"""
	if classification.read_only:
		return mt.ToolAnnotations(readOnlyHint=True, destructiveHint=False)
	annotations = mt.ToolAnnotations(readOnlyHint=False)
	if classification.destroys is False:
		annotations.destructiveHint = False
	return annotations


def impulse_meta(classification: StaticClassification) -> dict:
	def show(value):
		if value is None:
			return DYNAMIC
		return value.name.lower() if hasattr(value, "name") else value

	return {
		"radius": show(classification.radius),
		"destructive": show(classification.destroys),
		"reversibility": show(classification.reversibility),
		"item_count": show(classification.item_count),
		"always_confirm": classification.always,
	}


# Regenerates the tools with the correct nc object
def mcp_tool(tool, tool_name: str | None = None):
	# LangChain fills in this argument with the run's config. Found the same way LangChain does, so both agree on it.
	config_param = _get_runnable_config_param(tool)

	@wraps(tool)
	async def wrapper(*args, **kwargs):
		if config_param is not None:
			# There is no run for MCP calls; this also replaces anything a client sends for it
			kwargs[config_param] = {"configurable": {}}
		ctx = get_context()
		nc = ctx.get_state('nextcloud')
		tools = await get_exposed_tools(nc)
		invoked_name = tool_name or tool.__name__
		for t in tools:
			action = getattr(t, "coroutine", None) or getattr(t, "func", None)
			if action is None:
				continue
			candidate_name = getattr(t, "name", None) or getattr(action, "__name__", None)
			if candidate_name == invoked_name:
				if inspect.iscoroutinefunction(action):
					return await action(*args, **kwargs)
				result = await asyncio.to_thread(action, *args, **kwargs)
				if inspect.isawaitable(result):
					return await result
				return result
		raise RuntimeError("Tool not found")
	# MCP clients must not see the config argument
	signature = inspect.signature(tool)
	wrapper.__signature__ = signature.replace(parameters=[
		param for param in signature.parameters.values() if param.name != config_param
	])
	return wrapper