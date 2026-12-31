# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Requests offer only the core tool groups and the groups the conversation has used."""
import asyncio
import json
import os
import sys
import tempfile

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("APP_ID", "context_agent")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "9081")
os.environ.setdefault("APP_SECRET", "test-secret")
os.environ.setdefault("APP_VERSION", "2.13.0")
os.environ.setdefault("NEXTCLOUD_URL", "http://127.0.0.1:8080")
os.environ.setdefault("APP_PERSISTENT_STORAGE", tempfile.mkdtemp())

from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy, ImpulseRadius, impulse, read_only  # noqa: E402
from ex_app.lib.context_window import DEFAULT_CONTEXT_BUDGET  # noqa: E402
from ex_app.lib.tool_groups import LOAD_TOOL_GROUPS, ToolGroups  # noqa: E402
from ex_app.lib.tools import TOOL_GROUP_METADATA_KEY, TOOL_MODULE_METADATA_KEY, tool_group  # noqa: E402


def make_tool(name: str, module: str, group: str | None = None):
	@tool(name)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def the_tool() -> str:
		"""A tool for testing"""
		return name

	the_tool.metadata = {TOOL_MODULE_METADATA_KEY: module}
	if group:
		the_tool.metadata[TOOL_GROUP_METADATA_KEY] = group
	return the_tool


def all_tools():
	return [
		make_tool('get_current_datetime', 'datetime_info'),
		make_tool('list_talk_conversations', 'talk'),
		make_tool('send_message_to_conversation', 'talk'),
		make_tool('list_calendars', 'calendar'),
		make_tool('load_memory', 'memory'),
		make_tool('list_boards', 'deck'),
		make_tool('mcp_user_weather__forecast', 'mcp', 'mcp_user_weather'),
	]


LABELS = {'talk': 'Talk', 'calendar': 'Calendar and Tasks', 'deck': 'Deck', 'mcp': 'MCP Server'}


def names(tools):
	return [t.name for t in tools]


def call(name, args=None, call_id='c1'):
	return AIMessage(content='', tool_calls=[{'name': name, 'args': args or {}, 'id': call_id}])


def test_a_new_conversation_is_offered_the_core_groups_and_the_load_tool():
	groups = ToolGroups(all_tools(), LABELS)
	assert names(groups.offered([HumanMessage('hi')])) == ['get_current_datetime', 'load_memory', LOAD_TOOL_GROUPS]


def test_loaded_and_called_groups_are_offered_in_the_order_of_first_use():
	groups = ToolGroups(all_tools(), LABELS)
	messages = [
		HumanMessage('hi'),
		call(LOAD_TOOL_GROUPS, {'groups': ['deck', 'no_such_group', 'memory']}),
		ToolMessage('{}', tool_call_id='c1'),
		call('list_talk_conversations', call_id='c2'),
		ToolMessage('[]', tool_call_id='c2'),
		call(LOAD_TOOL_GROUPS, {'groups': ['talk', 'deck']}, call_id='c3'),
	]
	# Core groups and unknown ids are not loadable groups
	assert groups.groups_in_use(messages) == ['deck', 'talk']
	assert names(groups.offered(messages)) == [
		'get_current_datetime', 'load_memory', LOAD_TOOL_GROUPS,
		'list_boards', 'list_talk_conversations', 'send_message_to_conversation',
	]


def test_the_tool_list_only_grows_at_its_end():
	groups = ToolGroups(all_tools(), LABELS)
	messages = [HumanMessage('hi')]
	before = names(groups.offered(messages))
	messages.append(call(LOAD_TOOL_GROUPS, {'groups': ['calendar']}))
	after = names(groups.offered(messages))
	assert after[:len(before)] == before
	assert after[len(before):] == ['list_calendars']


def test_mcp_tools_are_grouped_by_server_and_labeled_by_module():
	tools = all_tools()
	assert tool_group(tools[-1]) == 'mcp_user_weather'
	assert tool_group(tools[1]) == 'talk'
	catalogue = ToolGroups(tools, LABELS).catalogue()
	assert '- mcp_user_weather (MCP Server): mcp_user_weather__forecast' in catalogue
	assert '- talk (Talk): list_talk_conversations, send_message_to_conversation' in catalogue
	# Core groups are offered anyway, so they are not listed
	assert 'load_memory' not in catalogue


def test_the_load_tool_names_the_loaded_tools_and_the_unknown_ids():
	groups = ToolGroups(all_tools(), LABELS)
	result = json.loads(asyncio.run(groups.load_tool.ainvoke({'groups': ['talk', 'nope']})))
	assert result['loaded'] == {'talk': ['list_talk_conversations', 'send_message_to_conversation']}
	assert result['unknown_groups'] == ['nope']
	assert 'talk' in result['groups']


def test_without_loadable_groups_there_is_no_load_tool_and_no_catalogue():
	groups = ToolGroups([make_tool('get_current_datetime', 'datetime_info')], LABELS)
	assert names(groups.offered([HumanMessage('hi')])) == ['get_current_datetime']
	assert groups.catalogue() == ''


def test_react_loads_a_group_and_offers_it_on_the_next_request():
	from nc_py_api import AsyncNextcloudApp

	from ex_app.lib import agent
	from ex_app.lib.nc_model import ChatWithNextcloud, Task

	scheduled = []

	async def get_tools(nc):
		return all_tools()

	async def get_confirmation_policy(nc):
		return ConfirmationPolicy()

	async def get_context_budget(nc):
		return DEFAULT_CONTEXT_BUDGET

	async def load_on_demand(nc):
		return True

	async def user_timezone_async(nc):
		return None

	replies = [
		{'output': '', 'tool_calls': json.dumps([{'name': LOAD_TOOL_GROUPS, 'args': {'groups': ['talk']}, 'id': 'c1'}])},
		{'output': '', 'tool_calls': json.dumps([{'name': 'list_talk_conversations', 'args': {}, 'id': 'c2'}])},
		{'output': 'done'},
	]

	async def schedule_task(self, task_input, prefer_streaming=False):
		scheduled.append(task_input)
		return Task(id=len(scheduled), status='STATUS_SUCCESSFUL', output=replies[len(scheduled) - 1])

	patches = [
		(agent, 'get_tools', get_tools),
		(agent, 'get_confirmation_policy', get_confirmation_policy),
		(agent, 'get_context_budget', get_context_budget),
		(agent, 'get_tool_loading_on_demand', load_on_demand),
		(agent, 'user_timezone_async', user_timezone_async),
		(ChatWithNextcloud, '_schedule_task', schedule_task),
	]
	originals = [(obj, name, getattr(obj, name)) for obj, name, _ in patches]
	for obj, name, value in patches:
		setattr(obj, name, value)
	try:
		task = {
			'type': 'core:contextagent:interaction',
			'input': {'input': 'which conversations do I have?', 'confirmation': 1, 'conversation_token': ''},
		}
		result = asyncio.run(agent.react(task, AsyncNextcloudApp()))
	finally:
		for obj, name, value in originals:
			setattr(obj, name, value)

	offered = [[t['function']['name'] for t in json.loads(s['tools'])] for s in scheduled]
	assert offered[0] == ['get_current_datetime', 'load_memory', LOAD_TOOL_GROUPS]
	assert offered[1] == offered[0] + ['list_talk_conversations', 'send_message_to_conversation']
	assert offered[2] == offered[1]
	assert '- talk (Talk):' in scheduled[0]['system_prompt']
	# The instructions stay the same while groups are loaded
	assert scheduled[0]['system_prompt'] == scheduled[2]['system_prompt']
	assert result['output'] == 'done'
	assert result['sources'] == [LOAD_TOOL_GROUPS, 'list_talk_conversations']


def test_a_new_conversation_sends_a_small_share_of_all_tool_descriptions():
	from langchain_core.utils.function_calling import convert_to_openai_tool

	from ex_app.lib.tools import get_categories
	from test_tool_classification_markers import _build_all_tools

	tools = []
	for module_name, module_tools in _build_all_tools().items():
		for t in module_tools:
			t.metadata = {**(t.metadata or {}), TOOL_MODULE_METADATA_KEY: module_name}
			tools.append(t)
	groups = ToolGroups(tools, get_categories())

	def size(ts):
		return len(json.dumps([convert_to_openai_tool(t) for t in ts]))

	first_request = size(groups.offered([HumanMessage('hi')])) + len(groups.catalogue())
	# About 2,800 of about 29,600 tokens with every built-in tool
	assert first_request < size(tools) * 0.15
	assert len(groups.catalogue()) < 6000
