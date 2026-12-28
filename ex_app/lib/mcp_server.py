# SPDX-FileCopyrightText: 2024 LangChain, Inc.
# SPDX-License-Identifier: MIT
import os
import time
import asyncio
import inspect
from functools import wraps

from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import Middleware, MiddlewareContext, CallNext
from fastmcp.server.dependencies import get_http_headers
from fastmcp.tools import FunctionTool, Tool
from langchain_core.tools.base import _get_runnable_config_param
from mcp import types as mt
from ex_app.lib.all_tools.lib.impulse import StaticClassification, static_classification
from ex_app.lib.mcp_notice import prepare_notice, send_notice
from ex_app.lib.nc_clients import user_client
from ex_app.lib.tools import TOOL_MODULE_METADATA_KEY, get_tools
import requests

# Seconds to wait for Nextcloud to tell us whose credentials a request carries
USER_LOOKUP_TIMEOUT = 10

def get_user(authorization_header: str) -> str:
	# The same way nc_py_api derives its endpoint from the environment
	endpoint = os.environ["NEXTCLOUD_URL"].removesuffix("/index.php").removesuffix("/")
	response = requests.get(
		f"{endpoint}/ocs/v2.php/cloud/user",
		headers={
			"Accept": "application/json",
			"Ocs-Apirequest": "1",
			"Authorization": authorization_header,
		},
		# Without one, a Nextcloud that never answers would hold the thread forever
		timeout=USER_LOOKUP_TIMEOUT,
	)
	if response.status_code != 200:
		raise Exception("Failed to get user info")
	return response.json()["ocs"]["data"]["id"]


class UserAuthMiddleware(Middleware):
	async def on_message(self, context: MiddlewareContext, call_next):
		# Middleware stores user info in context state
		authorization_header = get_http_headers().get("authorization")
		if authorization_header is None:
			raise Exception("Authorization header is missing/invalid")
		user = await asyncio.to_thread(get_user, authorization_header)
		if not user:
			raise Exception("Failed to get user info")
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
				for tool in nc_tools:
					register_tool(self.mcp, tool)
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


def register_tool(mcp, tool):
	"""Expose a LangChain tool on the MCP server, with the hints its markers allow."""
	tool_action = getattr(tool, "coroutine", None) or getattr(tool, "func", None)
	if tool_action is None:
		return
	tool_name = getattr(tool, "name", None)
	classification = static_classification(tool)
	annotations = tool_annotations(classification)
	meta = {IMPULSE_META_KEY: impulse_meta(classification)}
	wrapped = mcp_tool(tool_action, tool_name=tool_name or None)
	parameters = _explicit_parameters(tool)
	if parameters is not None and any(
			parameter.kind is inspect.Parameter.VAR_KEYWORD
			for parameter in inspect.signature(wrapped).parameters.values()
	):
		mcp.add_tool(FunctionTool(
			name=tool_name or tool_action.__name__,
			description=getattr(tool, "description", None),
			parameters=parameters,
			annotations=annotations,
			meta=meta,
			fn=wrapped,
		))
		return
	mcp.tool(
		name=tool_name or None,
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
				tool_args = {name: value for name, value in kwargs.items() if name != config_param}
				# Worked out before the call: afterwards a deleted item can no longer be looked up
				notice = await prepare_notice(nc, t, tool_args)
				if inspect.iscoroutinefunction(action):
					result = await action(*args, **kwargs)
				else:
					result = await asyncio.to_thread(action, *args, **kwargs)
					if inspect.isawaitable(result):
						result = await result
				if notice is not None:
					await send_notice(nc, notice)
				return result
		raise RuntimeError("Tool not found")
	# MCP clients must not see the config argument
	signature = inspect.signature(tool)
	wrapper.__signature__ = signature.replace(parameters=[
		param for param in signature.parameters.values() if param.name != config_param
	])
	return wrapper