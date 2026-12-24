# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The graph does not run or ask about a call again that was denied or kept failing,
and tells the user which checks of a confirmed call could not be made.

Runnable standalone (``PYTHONPATH=. python tests/test_repeated_calls.py``) or via pytest.
No network: the model is scripted and the tools are local.
"""
import asyncio
import itertools
import os
import sys
import tempfile

os.environ.setdefault('APP_ID', 'context_agent')
os.environ.setdefault('APP_HOST', '127.0.0.1')
os.environ.setdefault('APP_PORT', '9081')
os.environ.setdefault('APP_SECRET', 'test-secret')
os.environ.setdefault('APP_VERSION', '2.9.1')
os.environ.setdefault('NEXTCLOUD_URL', 'http://127.0.0.1:8080')
os.environ.setdefault('APP_PERSISTENT_STORAGE', tempfile.mkdtemp())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from nc_py_api._exceptions import NextcloudException  # noqa: E402
from niquests import ConnectionError as RequestConnectionError  # noqa: E402

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, impulse, item_count, reversibility  # noqa: E402
from ex_app.lib.graph import (  # noqa: E402
	CONFIRM_TOOLS_NODE,
	MAX_IDENTICAL_FAILURES,
	OUTCOME_BLOCKED,
	OUTCOME_DENIED,
	OUTCOME_FAILED,
	OUTCOME_KEY,
	answer_denied_calls,
	find_repeated_calls,
	get_graph,
	model_for_turn,
	is_server_unavailable,
)
from ex_app.lib.jsonplus import JsonPlusSerializer  # noqa: E402
from ex_app.lib.memorysaver import InMemorySaver  # noqa: E402

WRITE_ARGS = {'path': '/Notes/digest.md', 'content': 'two bullet points'}
WRITES = []


@tool
@impulse(ImpulseRadius.SELF)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def write_note(path: str, content: str):
	"""Write a note into the user's own folder, on a server that keeps throttling."""
	WRITES.append(path)
	raise NextcloudException(429, 'Too Many Requests')


def _lookup_fails(path=None):
	raise NextcloudException(429, 'Too Many Requests')


@tool
@impulse(_lookup_fails)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def share_note(path: str):
	"""Share a note; who can reach it cannot be looked up."""
	return 'shared'


def _call(name, args, call_id):
	return {'name': name, 'args': args, 'id': call_id, 'type': 'tool_call'}


def _tool_message(call_id, outcome):
	return ToolMessage(content='...', tool_call_id=call_id, status='error', additional_kwargs={OUTCOME_KEY: outcome})


# What the scripted model answers when it gets no tools
FINAL_ANSWER = 'The note could not be written.'


def _scripted_model(*calls):
	"""A model that makes the given calls, one per step, and repeats the last one forever --
	unless it gets no tools, like agent.py's call_model then, and can only answer.
	"""
	ids = itertools.count()

	async def call_model(state, config):
		model, update = model_for_turn(state, 'with tools', lambda: 'without tools')
		if model == 'without tools':
			return {'messages': [AIMessage(content=FINAL_ANSWER)], **update}
		step = next(ids)
		name, args = calls[min(step, len(calls) - 1)]
		return {'messages': [AIMessage(content='', tool_calls=[_call(name, args, f'c{step}')])]}
	return call_model


async def _run(call_model, tools, *inputs):
	"""Run the graph over each input in turn, like agent.py does for each task."""
	graph, classifications = await get_graph(call_model, tools, InMemorySaver())
	config = {'configurable': {'thread_id': 't'}}
	for graph_input in inputs:
		if callable(graph_input):
			graph_input = graph_input(graph.get_state(config))
		async for _ in graph.astream(graph_input, config, stream_mode='values'):
			pass
	return graph.get_state(config), classifications


def _deny(snapshot):
	"""What agent.py sends for a Cancel."""
	return {'messages': answer_denied_calls(snapshot.values['messages'][-1].tool_calls, '')}


def _reply(text):
	"""What agent.py sends when the user types a message instead of answering the card."""
	return lambda snapshot: {'messages': answer_denied_calls(snapshot.values['messages'][-1].tool_calls, text)}


def test_failed_call_is_repeated_once_then_turned_away_then_stopped():
	WRITES.clear()
	snapshot, _ = asyncio.run(_run(
		_scripted_model(('write_note', WRITE_ARGS)), [write_note], {'messages': [HumanMessage('write the digest')]},
	))
	assert snapshot.next == (), snapshot.next
	assert len(WRITES) == MAX_IDENTICAL_FAILURES, WRITES
	tool_messages = [m for m in snapshot.values['messages'] if isinstance(m, ToolMessage)]
	outcomes = [m.additional_kwargs.get(OUTCOME_KEY) for m in tool_messages]
	assert outcomes == [OUTCOME_FAILED, OUTCOME_FAILED, OUTCOME_BLOCKED, OUTCOME_BLOCKED], outcomes
	assert 'Do not keep retrying' in tool_messages[0].content, tool_messages[0].content
	assert 'No tools are available' in tool_messages[-1].content, tool_messages[-1].content
	assert snapshot.values['messages'][-1].content == FINAL_ANSWER
	assert not snapshot.values.get('tools_withheld')


def test_denied_call_is_not_asked_about_again():
	snapshot, _ = asyncio.run(_run(
		_scripted_model(('share_note', {'path': '/Notes/digest.md'})), [share_note],
		{'messages': [HumanMessage('share the digest')]},
		_deny,
	))
	assert snapshot.next == (), snapshot.next
	assert snapshot.values['messages'][-1].content == FINAL_ANSWER


def test_denied_call_with_other_arguments_is_asked_about():
	snapshot, _ = asyncio.run(_run(
		_scripted_model(('share_note', {'path': '/Notes/a.md'}), ('share_note', {'path': '/Notes/b.md'})),
		[share_note],
		{'messages': [HumanMessage('share the notes')]},
		_deny,
	))
	assert snapshot.next == (CONFIRM_TOOLS_NODE,), snapshot.next


@tool('request_access')
@impulse(_lookup_fails)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def ask_for_access(app: str, reason: str, item: str | None = None):
	"""Ask for access; always confirmed, like the real tool."""
	return 'granted'


def _access_requests(*requests):
	return asyncio.run(_run(
		_scripted_model(*(('request_access', request) for request in requests)),
		[ask_for_access],
		{'messages': [HumanMessage('read the notes')]},
		_deny,
	))[0]


def test_denied_access_request_is_not_repeated_with_another_reason():
	snapshot = _access_requests(
		{'app': 'files', 'item': 'path:/a.md', 'reason': 'to read it'},
		{'app': 'files', 'item': 'path:/a.md', 'reason': 'you asked me to read it'},
	)
	assert snapshot.next == (), snapshot.next
	assert snapshot.values['messages'][-1].content == FINAL_ANSWER


def test_denied_access_request_does_not_rule_out_another_item():
	snapshot = _access_requests(
		{'app': 'files', 'item': 'path:/a.md', 'reason': 'to read it'},
		{'app': 'files', 'item': 'path:/b.md', 'reason': 'to read it'},
	)
	assert snapshot.next == (CONFIRM_TOOLS_NODE,), snapshot.next


def test_typed_reply_does_not_forbid_the_call():
	snapshot, _ = asyncio.run(_run(
		_scripted_model(('share_note', {'path': '/Notes/a.md'})),
		[share_note],
		{'messages': [HumanMessage('share the note')]},
		_reply('yes, go ahead'),
	))
	assert snapshot.next == (CONFIRM_TOOLS_NODE,), snapshot.next


def test_cancel_marks_the_calls_as_denied():
	calls = [_call('share_note', {'path': '/Notes/a.md'}, 'c1'), _call('write_note', WRITE_ARGS, 'c2')]
	answers = answer_denied_calls(calls, '')
	assert [m.tool_call_id for m in answers] == ['c1', 'c2']
	assert all(m.additional_kwargs.get(OUTCOME_KEY) == OUTCOME_DENIED for m in answers), answers
	assert all(m.status == 'error' for m in answers), answers
	assert 'Do not make this call again' in answers[0].content, answers[0].content


def test_cancelled_access_request_only_rules_out_its_item():
	calls = [
		_call('request_access', {'app': 'files', 'item': 'path:/Other/notes.md', 'reason': 'to read it'}, 'c1'),
		_call('request_access', {'app': 'deck', 'reason': 'to list cards'}, 'c2'),
	]
	item, whole_app = answer_denied_calls(calls, '')
	assert 'path:/Other/notes.md in app "files"' in item.content, item.content
	assert 'the whole app "deck"' in whole_app.content, whole_app.content
	for answer in (item, whole_app):
		assert 'Do not make this call again' not in answer.content, answer.content
		assert 'this item again or another one' in answer.content, answer.content
		assert answer.additional_kwargs.get(OUTCOME_KEY) == OUTCOME_DENIED, answer.additional_kwargs


def test_typed_reply_is_passed_on_without_marking_a_denial():
	answers = answer_denied_calls([_call('share_note', {'path': '/Notes/a.md'}, 'c1')], 'use the other folder')
	assert OUTCOME_KEY not in answers[0].additional_kwargs, answers[0].additional_kwargs
	assert 'use the other folder' in answers[0].content, answers[0].content


def test_new_user_message_allows_a_denied_call_again():
	snapshot, _ = asyncio.run(_run(
		_scripted_model(('share_note', {'path': '/Notes/a.md'})),
		[share_note],
		{'messages': [HumanMessage('share the note')]},
		_deny,
		{'messages': [HumanMessage('share it after all')]},
	))
	assert snapshot.next == (CONFIRM_TOOLS_NODE,), snapshot.next


def test_failed_lookup_is_marked_unchecked():
	snapshot, classifications = asyncio.run(_run(
		_scripted_model(('share_note', {'path': '/Notes/a.md'})), [share_note],
		{'messages': [HumanMessage('share the note')]},
	))
	assert snapshot.next == (CONFIRM_TOOLS_NODE,), snapshot.next
	annotated = classifications.annotate(snapshot.values['messages'][-1].tool_calls)
	assert annotated[0]['impulse_radius'] == 'external', annotated
	assert annotated[0]['unchecked'] == ['impulse_radius'], annotated


def test_model_for_turn_withholds_tools_for_one_turn_only():
	assert model_for_turn({'messages': []}, 'with tools', lambda: 'without tools') == ('with tools', {})
	model, update = model_for_turn({'messages': [], 'tools_withheld': True}, 'with tools', lambda: 'without tools')
	assert model == 'without tools'
	assert update == {'tools_withheld': False}


def test_find_repeated_calls_matches_tool_and_arguments():
	messages = [
		HumanMessage('go'),
		AIMessage(content='', tool_calls=[_call('write_note', {'b': 2, 'a': 1}, 'c1')]),
		_tool_message('c1', OUTCOME_DENIED),
		AIMessage(content='', tool_calls=[
			_call('write_note', {'a': 1, 'b': 2}, 'c2'),
			_call('write_note', {'a': 1, 'b': 3}, 'c3'),
			_call('share_note', {'a': 1, 'b': 2}, 'c4'),
		]),
	]
	assert find_repeated_calls(messages) == {'c2': OUTCOME_DENIED}


def test_find_repeated_calls_ignores_answers_without_an_outcome():
	messages = [
		HumanMessage('go'),
		AIMessage(content='', tool_calls=[_call('write_note', WRITE_ARGS, 'c1')]),
		ToolMessage(content='done', tool_call_id='c1'),
		AIMessage(content='', tool_calls=[_call('write_note', WRITE_ARGS, 'c2')]),
	]
	assert find_repeated_calls(messages) == {}


def test_server_unavailable_errors():
	assert is_server_unavailable(NextcloudException(429, 'Too Many Requests'))
	assert is_server_unavailable(NextcloudException(503, 'Service Unavailable'))
	assert is_server_unavailable(RequestConnectionError('refused'))
	assert is_server_unavailable(TimeoutError())
	assert not is_server_unavailable(NextcloudException(404, 'Not Found'))
	assert not is_server_unavailable(ValueError('Invalid path'))


def test_outcome_survives_the_conversation_token():
	serde = JsonPlusSerializer()
	message = _tool_message('c1', OUTCOME_DENIED)
	restored = serde.loads_typed(serde.dumps_typed({'messages': [message]}))['messages'][0]
	assert restored.additional_kwargs[OUTCOME_KEY] == OUTCOME_DENIED
	assert restored.status == 'error'


if __name__ == '__main__':
	failures = 0
	for name, fn in sorted(globals().items()):
		if name.startswith('test_') and callable(fn):
			try:
				fn()
				print(f'PASS {name}')
			except Exception as exc:
				failures += 1
				print(f'FAIL {name}: {exc!r}')
	raise SystemExit(1 if failures else 0)
