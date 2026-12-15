# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Confirmation labels: what a tool names the item it touches as, and that only
calls the user is asked about are labelled.

Runnable standalone (``python tests/test_confirmation_label.py``) or via pytest.
No network: the lookups are local.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from ex_app.lib.all_tools.lib import impulse as impulse_module  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import (  # noqa: E402
	LABEL_MAX_LENGTH,
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	describe_tool_call,
	highlighted_arguments,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.graph import CONFIRM_TOOLS_NODE, get_graph  # noqa: E402
from ex_app.lib.memorysaver import InMemorySaver  # noqa: E402

CARDS = {7: 'Printer on fire'}
looked_up = []


async def _card_labels(card_id):
	looked_up.append(card_id)
	return {'card': CARDS[card_id], 'board': 'Support'}


@tool
@impulse(ImpulseRadius.GROUP)
@reversibility(Reversibility.IRREVERSIBLE)
@item_count(1)
@confirmation_display(labels=_card_labels, highlight=('text',))
async def add_note(card_id: int, text: str):
	"""Add a note to a card."""
	return 'added'


@tool
@impulse(ImpulseRadius.SELF)
@read_only
@confirmation_display(labels=_card_labels)
async def read_card(card_id: int):
	"""Read a card."""
	return CARDS[card_id]


@tool
@impulse(ImpulseRadius.EXTERNAL)
@reversibility(Reversibility.IRREVERSIBLE)
@item_count(1)
async def send_mail(to: str, body: str):
	"""Send a mail."""
	return 'sent'


@tool
@impulse(ImpulseRadius.SELF)
@confirmation_display(labels=lambda text: {'card': text})
async def echo(text: str):
	"""A tool whose label is whatever it is given."""


@tool
@impulse(ImpulseRadius.SELF)
@confirmation_display(labels=lambda text: {'swimlane': text})
async def off_list(text: str):
	"""A tool whose label goes by a name nobody agreed on."""


@tool
@impulse(ImpulseRadius.SELF)
@confirmation_display(labels=lambda text: f'Card "{text}"')
async def one_line(text: str):
	"""A tool whose label is a single string."""


def test_labels_are_built_from_the_arguments():
	labels = asyncio.run(describe_tool_call(add_note, {'text': 'long note', 'card_id': 7}))
	assert labels == {'card': 'Printer on fire', 'board': 'Support'}
	# the order the hook gives is the order the user reads
	assert list(labels) == ['card', 'board']


def test_names_must_come_from_the_shared_list():
	assert asyncio.run(describe_tool_call(off_list, {'text': 'x'})) is None
	assert asyncio.run(describe_tool_call(one_line, {'text': 'x'})) is None


def test_an_unknown_name_leaves_the_known_ones():
	@tool
	@impulse(ImpulseRadius.SELF)
	@confirmation_display(labels=lambda: {'card': 'Fix login', 'swimlane': 'Backend', 'board': 'Sprint 12'})
	async def mixed():
		"""A tool with one name nobody agreed on."""

	assert asyncio.run(describe_tool_call(mixed, {})) == {'card': 'Fix login', 'board': 'Sprint 12'}


def test_several_items_stay_a_list():
	@tool
	@impulse(ImpulseRadius.SELF)
	@confirmation_display(labels=lambda: {'recipients': ['bob@example.com', '', 'a\u200b, b'], 'options': []})
	async def listed():
		"""A tool naming several items under one name."""

	# a comma inside an item stays inside it, empty items and empty lists go
	assert asyncio.run(describe_tool_call(listed, {})) == {'recipients': ['bob@example.com', 'a, b']}


def test_no_label_without_a_hook():
	assert asyncio.run(describe_tool_call(send_mail, {'to': 'a@b.c', 'body': 'hi'})) is None
	assert asyncio.run(describe_tool_call(None, {})) is None


def test_failing_or_empty_hook_gives_no_label():
	# the card does not exist, so the lookup raises
	assert asyncio.run(describe_tool_call(add_note, {'card_id': 99})) is None
	assert asyncio.run(describe_tool_call(echo, {'text': '  \n '})) is None
	assert asyncio.run(describe_tool_call(echo, {})) is None


async def _slow_label(text):
	await asyncio.sleep(10)
	return {'card': text}


@tool
@impulse(ImpulseRadius.SELF)
@confirmation_display(labels=_slow_label)
async def slow(text: str):
	"""A tool whose label lookup hangs."""


def test_invisible_characters_are_dropped():
	# a title chosen by an outsider: a right-to-left override, a zero-width space
	# and a tab
	labels = asyncio.run(describe_tool_call(echo, {'text': 'Invoice\u202e fdp.exe\u200b\tpaid'}))
	assert labels == {'card': 'Invoice fdp.exe paid'}


def test_slow_hook_gives_no_label():
	timeout = impulse_module.LABEL_TIMEOUT_SECONDS
	impulse_module.LABEL_TIMEOUT_SECONDS = 0.05
	try:
		assert asyncio.run(describe_tool_call(slow, {'text': 'x'})) is None
	finally:
		impulse_module.LABEL_TIMEOUT_SECONDS = timeout


def test_each_label_is_one_short_line():
	assert asyncio.run(describe_tool_call(echo, {'text': 'two\nlines'})) == {'card': 'two lines'}
	value = asyncio.run(describe_tool_call(echo, {'text': 'x' * 1000}))['card']
	assert len(value) == LABEL_MAX_LENGTH and value.endswith('…')


def test_empty_values_are_left_out():
	@tool
	@impulse(ImpulseRadius.SELF)
	@confirmation_display(labels=lambda: {'card': 'Fix login', 'stack': None, 'board': ' '})
	async def partial():
		"""A tool that knows only some of its items."""

	assert asyncio.run(describe_tool_call(partial, {})) == {'card': 'Fix login'}


def _run_turn(tool_calls):
	responses = iter([AIMessage(content='', tool_calls=tool_calls), AIMessage(content='Done.')])

	async def call_model(state, config):
		return {'messages': [next(responses)]}

	async def run():
		graph, classifications = await get_graph(
			call_model, [add_note, read_card, send_mail], InMemorySaver(),
		)
		thread = {'configurable': {'thread_id': 't'}}
		async for _ in graph.astream({'messages': [HumanMessage(content='go')]}, thread, stream_mode='values'):
			pass
		snapshot = graph.get_state(thread)
		return snapshot.next, classifications.annotate(snapshot.values['messages'][1].tool_calls)

	return asyncio.run(run())


def test_highlight_names_what_the_call_sets():
	assert highlighted_arguments(add_note, {'card_id': 7, 'text': 'Call the fire brigade'}) == ['text']
	# an argument the call leaves out or empty has nothing to show
	assert highlighted_arguments(add_note, {'card_id': 7}) == []
	assert highlighted_arguments(add_note, {'card_id': 7, 'text': ''}) == []
	assert highlighted_arguments(send_mail, {'to': 'a@b.c', 'body': 'hi'}) == []


def test_highlight_works_without_labels():
	@tool
	@impulse(ImpulseRadius.SELF)
	@confirmation_display(highlight=('title', 'body'))
	async def create_note(body: str, title: str):
		"""A tool with nothing to look up."""

	# the tool's order, not the call's
	assert highlighted_arguments(create_note, {'body': 'b', 'title': 't'}) == ['title', 'body']
	assert asyncio.run(describe_tool_call(create_note, {'title': 't'})) is None


def test_highlighting_a_parameter_the_tool_lacks_fails_at_once():
	try:
		@confirmation_display(highlight=('subjct',))
		async def misspelled(subject: str):
			"""A tool with a typo in its highlight."""
	except ValueError as e:
		assert 'subjct' in str(e)
	else:
		raise AssertionError('a misspelled highlight was accepted')


def test_confirmed_calls_carry_their_labels():
	looked_up.clear()
	next_node, actions = _run_turn([
		{'name': 'add_note', 'args': {'card_id': 7, 'text': 'Call the fire brigade'}, 'id': 'c1'},
		{'name': 'send_mail', 'args': {'to': 'a@b.c', 'body': 'hi'}, 'id': 'c2'},
	])
	assert next_node == (CONFIRM_TOOLS_NODE,)
	assert actions[0]['labels'] == {'card': 'Printer on fire', 'board': 'Support'}
	assert actions[0]['highlighted'] == ['text']
	assert actions[0]['impulse_radius'] == 'group'
	assert 'labels' not in actions[1] and 'highlighted' not in actions[1]
	assert looked_up == [7]


def test_calls_that_run_right_away_are_not_labelled():
	looked_up.clear()
	next_node, _actions = _run_turn([
		{'name': 'read_card', 'args': {'card_id': 7}, 'id': 'c1'},
	])
	assert next_node == ()
	assert looked_up == []


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
