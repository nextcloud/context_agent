# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Each call of a batch is answered with its own result, also when another one raises.

Runnable standalone (``PYTHONPATH=. python tests/test_tool_batch_errors.py``) or via pytest.
No network: the model is scripted and the tools are local.
"""
import asyncio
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

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, impulse, item_count, reversibility  # noqa: E402
from ex_app.lib.graph import OUTCOME_FAILED, OUTCOME_KEY, find_repeated_calls, get_graph  # noqa: E402
from ex_app.lib.memorysaver import InMemorySaver  # noqa: E402

SENT = []


@tool
@impulse(ImpulseRadius.SELF)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def send_email(to: str):
	"""Send an email; still running when add_card fails."""
	await asyncio.sleep(0.05)
	SENT.append(to)
	return f'sent to {to}'


@tool
@impulse(ImpulseRadius.SELF)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def add_card(title: str):
	"""Add a card, which always fails."""
	raise ValueError('deck down')


@tool
@impulse(ImpulseRadius.SELF)
@reversibility(Reversibility.REVERSIBLE)
@item_count(1)
async def write_note(path: str):
	"""Write a note, on a server that keeps throttling."""
	raise NextcloudException(429, 'Too Many Requests')


TOOLS = [send_email, add_card, write_note]
SEND_EMAIL = ('send_email', {'to': 'alice'})
ADD_CARD = ('add_card', {'title': 'Follow up'})
WRITE_NOTE = ('write_note', {'path': '/a.md'})


def _batch(step, calls):
	return AIMessage(content='', tool_calls=[
		{'name': name, 'args': args, 'id': f'{name}-{step}', 'type': 'tool_call'} for name, args in calls
	])


def _run_batch(*calls, times=1):
	"""Let the model make the same batch of calls a number of times, then answer."""
	SENT.clear()

	async def run():
		step = 0

		async def call_model(state, config):
			nonlocal step
			step += 1
			return {'messages': [_batch(step, calls) if step <= times else AIMessage(content='done')]}

		graph, _ = await get_graph(call_model, TOOLS, InMemorySaver())
		result = await graph.ainvoke(
			{'messages': [HumanMessage('do it')]}, {'configurable': {'thread_id': 't'}},
		)
		return result['messages']
	return asyncio.run(run())


def _answers(messages):
	answers = [m for m in messages if isinstance(m, ToolMessage)]
	by_id = {m.tool_call_id: m for m in answers}
	assert len(by_id) == len(answers), answers
	return by_id


def test_successful_call_keeps_its_result_when_another_one_fails():
	answers = _answers(_run_batch(SEND_EMAIL, ADD_CARD))
	assert set(answers) == {'send_email-1', 'add_card-1'}, answers

	sent = answers['send_email-1']
	assert SENT == ['alice'], SENT
	assert sent.content == 'sent to alice', sent
	assert sent.status == 'success', sent
	assert OUTCOME_KEY not in sent.additional_kwargs, sent

	failed = answers['add_card-1']
	assert failed.name == 'add_card', failed
	assert failed.status == 'error', failed
	assert "ValueError('deck down')" in failed.content, failed
	assert 'please fix your mistakes' in failed.content, failed
	assert failed.additional_kwargs[OUTCOME_KEY] == OUTCOME_FAILED, failed


def test_every_failing_call_is_answered_with_its_own_error():
	answers = _answers(_run_batch(ADD_CARD, WRITE_NOTE))
	assert set(answers) == {'add_card-1', 'write_note-1'}, answers
	assert all(m.status == 'error' for m in answers.values()), answers
	assert all(m.additional_kwargs[OUTCOME_KEY] == OUTCOME_FAILED for m in answers.values()), answers

	assert 'deck down' in answers['add_card-1'].content, answers
	assert 'please fix your mistakes' in answers['add_card-1'].content, answers
	assert 'Too Many Requests' in answers['write_note-1'].content, answers
	assert 'Do not keep retrying' in answers['write_note-1'].content, answers


def test_only_the_failing_call_counts_as_a_failure_when_repeated():
	messages = _run_batch(SEND_EMAIL, ADD_CARD, times=2)
	pending = _batch(3, [SEND_EMAIL, ADD_CARD])
	assert find_repeated_calls([*messages, pending]) == {'add_card-3': OUTCOME_FAILED}


if __name__ == '__main__':
	for name, func in list(globals().items()):
		if name.startswith('test_') and callable(func):
			func()
			print(f'ok {name}')
