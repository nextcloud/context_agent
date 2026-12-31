# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offering the model only the tools a conversation needs

The tool descriptions are sent with every request to the model. With every app's tools
they take up most of the context budget, and every MCP server a user adds makes it worse.
So when tools are loaded on demand, a request offers only the core groups and the
load_tool_groups tool, plus the groups the conversation has used. The model learns the
other groups from a short catalogue in its instructions and loads them by id.

Which groups a conversation uses is read from its messages, so it needs no state of its
own: a group counts as used once it was loaded or one of its tools was called. Groups
keep the order in which they were first used, so the tool list of a conversation only
grows at its end and the start of each request stays the same from one request to the next.
"""
import json
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.tools import BaseTool, tool

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, impulse, read_only
from ex_app.lib.tools import TOOL_MODULE_METADATA_KEY, tool_group

LOAD_TOOL_GROUPS = "load_tool_groups"

# Offered on every request: what the instructions refer to, and cheap enough to always send
CORE_TOOL_GROUPS = ('datetime_info', 'memory', 'nextcloud_links', 'skills')


class ToolGroups:
	"""The available tools by group, and which of them a request offers"""

	def __init__(self, tools: Sequence[BaseTool], labels: dict[str, str]):
		self.by_group: dict[str, list[BaseTool]] = {}
		for t in tools:
			self.by_group.setdefault(tool_group(t), []).append(t)
		self.group_of = {t.name: tool_group(t) for t in tools}
		self.labels = labels
		self.core = [group for group in self.by_group if group in CORE_TOOL_GROUPS]
		self.loadable = [group for group in self.by_group if group not in CORE_TOOL_GROUPS]
		self.load_tool = self._make_load_tool()

	def groups_in_use(self, messages: Sequence[BaseMessage]) -> list[str]:
		"""The loadable groups the conversation loaded or called a tool of, in the order of first use"""
		used: dict[str, None] = {}
		for message in messages:
			if not isinstance(message, AIMessage):
				continue
			for call in message.tool_calls:
				if call['name'] == LOAD_TOOL_GROUPS:
					groups = (call.get('args') or {}).get('groups') or []
				else:
					groups = [self.group_of.get(call['name'])]
				for group in groups:
					if group in self.loadable:
						used[group] = None
		return list(used)

	def offered(self, messages: Sequence[BaseMessage]) -> list[BaseTool]:
		"""The tools to send with the next request"""
		tools = [t for group in self.core for t in self.by_group[group]]
		if self.loadable:
			tools.append(self.load_tool)
		return tools + [t for group in self.groups_in_use(messages) for t in self.by_group[group]]

	def catalogue(self) -> str:
		"""The instructions about loading groups, the same for every request of a user"""
		if not self.loadable:
			return ""
		lines = "\n".join(
			f"- {group} ({self._label(group)}): {', '.join(t.name for t in self.by_group[group])}"
			for group in self.loadable
		)
		return (
			"Only some of your tools are offered right away. The others are grouped by app and listed below."
			f" When a request needs a tool of a group, first call `{LOAD_TOOL_GROUPS}` with the ids of the"
			" groups you need. Their tools are offered from your next step on, for the rest of the conversation."
			" Do not mention tool groups to the user.\n\nTool groups:\n" + lines + "\n\n"
		)

	def _label(self, group: str) -> str:
		# Groups that split a module, like one per MCP server, carry the module's label
		module = (self.by_group[group][0].metadata or {}).get(TOOL_MODULE_METADATA_KEY)
		return self.labels.get(group) or self.labels.get(module) or group

	def _make_load_tool(self) -> BaseTool:
		by_group, loadable = self.by_group, self.loadable

		@tool(LOAD_TOOL_GROUPS)
		@impulse(ImpulseRadius.SELF)
		@read_only
		async def load_tool_groups(groups: list[str]) -> str:
			"""
			Make the tools of the given groups available, so you can call them from your next step on
			:param groups: the ids of the groups from the list of tool groups in your instructions
			:return: the tools that are now available, and any id that is not a group
			"""
			loaded = {group: [t.name for t in by_group[group]] for group in groups if group in by_group}
			unknown = [group for group in groups if group not in by_group]
			result: dict = {'loaded': loaded}
			if unknown:
				result['unknown_groups'] = unknown
				result['groups'] = loadable
			return json.dumps(result)

		return load_tool_groups
