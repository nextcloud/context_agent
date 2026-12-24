# SPDX-FileCopyrightText: 2024 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import json
import traceback
from collections import Counter
from typing import Any, Awaitable, Callable, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from langgraph.graph import StateGraph, END
from langgraph.graph.message import add_messages
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from niquests import ConnectionError as RequestConnectionError, Timeout
from typing_extensions import TypedDict, Annotated, NotRequired

from ex_app.lib.all_tools.lib.impulse import (
	ALLOWED_CALL,
	CallClassification,
	ConfirmationPolicy,
	classify_destructive,
	classify_item_count,
	classify_reversibility,
	classify_tool_call,
	describe_tool_call,
	highlighted_arguments,
	is_always_allowed,
	is_always_confirmed,
)
from ex_app.lib.all_tools.lib.scope import REQUEST_ACCESS_TOOL_NAME, describe_item

# The two tool nodes hold the same tools; only one of them is interrupted before.
# Which one a batch of calls is routed to is decided by the ConfirmationPolicy.
# The node names are part of the persisted conversation state, so they are kept
# as-is to not break conversations that are waiting for a confirmation across an
# app update.
AUTO_TOOLS_NODE = "safe_tools"
CONFIRM_TOOLS_NODE = "dangerous_tools"
# Answer calls that repeat a call which was denied or kept failing, instead of
# running them or asking the user about them again.
REPEATED_CALLS_NODE = "repeated_calls"
# Once the model insists on a call that was already turned away, it gets one more
# turn without tools, so it can only tell the user what could not be done.
STOP_REPEATED_CALLS_NODE = "stop_repeated_calls"
# Answers a batch of calls of which some are outside the scope of the agent, without running any
OUT_OF_SCOPE_NODE = "out_of_scope_calls"

# Kept in the additional_kwargs of the ToolMessages the agent writes itself, so the
# repeat guard can tell from the conversation how a call went.
OUTCOME_KEY = 'context_agent_outcome'
OUTCOME_DENIED = 'denied'
OUTCOME_FAILED = 'failed'
OUTCOME_BLOCKED = 'blocked'
# Turned away as outside the scope; counted like a failure until the agent asks for access
OUTCOME_OUT_OF_SCOPE = 'out_of_scope'

# A failed call may be repeated once, as the failure may have been a passing one.
MAX_IDENTICAL_FAILURES = 2


class AgentState(TypedDict):
	"""The state of the agent."""

	# add_messages is a reducer
	# See https://langchain-ai.github.io/langgraph/concepts/low_level/#reducers
	messages: Annotated[Sequence[BaseMessage], add_messages]
	# Summary of the earlier turns that no longer fit into the context window, see context_window.py
	summary: NotRequired[str]
	# The model's next turn gets no tools, see STOP_REPEATED_CALLS_NODE
	tools_withheld: NotRequired[bool]


class CallClassifications:
	"""What the router worked out about each tool call it has routed.

	Every dimension of a call is settled while routing it, before
	the run stops to ask the user about it. Keeping them here lets the caller
	describe the calls it is asking about without running the hooks -- several of
	which query the Nextcloud API -- a second time.

	Records are keyed by tool call id, which is unique to a call, so a record left
	behind by an earlier turn can never be read as this turn's answer.
	"""

	def __init__(self, policy: ConfirmationPolicy):
		self._policy = policy
		self._by_call_id: dict[str, CallClassification] = {}
		self._labels_by_call_id: dict[str, dict[str, str | list[str]]] = {}
		self._highlighted_by_call_id: dict[str, list[str]] = {}

	def record(self, tool_call, classification: CallClassification) -> None:
		call_id = tool_call.get('id')
		if call_id is None:
			return
		self._by_call_id[call_id] = classification

	def record_labels(self, tool_call, labels: dict[str, str | list[str]] | None, highlighted: list[str] = ()) -> None:
		call_id = tool_call.get('id')
		if call_id is None:
			return
		if labels:
			self._labels_by_call_id[call_id] = labels
		if highlighted:
			self._highlighted_by_call_id[call_id] = list(highlighted)

	def annotate(self, tool_calls) -> list[dict]:
		"""The tool calls as they go out to the user, each carrying how far it
		reaches, whether it takes something away, whether it can be taken back and
		how many items it touches.

		Counting stops once the count limit is reached, so ``item_count`` is a lower
		bound unless ``item_count_exact`` says otherwise; it is None when nobody can
		tell.

		A call whose tool names the items it touches carries them as ``labels``, a
		map from the names in :data:`~ex_app.lib.all_tools.lib.impulse.LABEL_FIELDS`
		to what the items are called, see
		:func:`~ex_app.lib.all_tools.lib.impulse.confirmation_display`; the others
		have no ``labels`` key at all. The arguments its tool highlights, the ones
		that are what the call sends or sets, are listed by name in ``highlighted``,
		also left out when there are none.

		A call no record was kept for -- a tool name the model made up, which no
		node can run -- is passed on as it came in rather than guessed at.
		"""
		annotated = []
		for tool_call in tool_calls:
			call = dict(tool_call)
			classification = self._by_call_id.get(tool_call.get('id'))
			if classification is not None:
				call['impulse_radius'] = classification.radius.name.lower()
				call['destructive'] = classification.destroys
				call['reversibility'] = classification.reversibility.name.lower()
				call['item_count'] = classification.item_count
				call['item_count_exact'] = (
					classification.item_count is not None
					and classification.item_count < self._policy.count_limit
				)
				call['unchecked'] = sorted(classification.unchecked)
			labels = self._labels_by_call_id.get(tool_call.get('id'))
			if labels is not None:
				call['labels'] = labels
			highlighted = self._highlighted_by_call_id.get(tool_call.get('id'))
			if highlighted:
				call['highlighted'] = highlighted
			annotated.append(call)
		return annotated


def is_server_unavailable(error: BaseException) -> bool:
	"""Whether an error says the server is busy or unreachable, rather than that the call was wrong."""
	if isinstance(error, (RequestConnectionError, Timeout, ConnectionError, TimeoutError)):
		return True
	status = getattr(error, 'status_code', None)
	if status is None:
		status = getattr(getattr(error, 'response', None), 'status_code', None)
	return isinstance(status, int) and (status == 429 or status >= 500)


def handle_tool_error(state) -> dict:
	error = state.get("error")
	tool_calls = state["messages"][-1].tool_calls
	lines = traceback.format_exception(error)
	print("\n".join(lines))
	if is_server_unavailable(error):
		hint = ("The server is busy or unavailable, so the same call will most likely fail again right now."
		        " Do not keep retrying it; tell the user what could not be done.")
	else:
		hint = "please fix your mistakes."
	return {
		"messages": [
			ToolMessage(
				content=f"Error: {repr(error)}\n {hint}",
				tool_call_id=tc["id"],
				name=tc["name"],
				status="error",
				additional_kwargs={OUTCOME_KEY: OUTCOME_FAILED},
			)
			for tc in tool_calls
		]
	}


def _denied_content(tool_call) -> str:
	"""What the agent is told about a call the user cancelled."""
	if tool_call["name"] != REQUEST_ACCESS_TOOL_NAME:
		return ("The user denied the tool call. Do not make this call again in this conversation."
		        " If the task cannot be completed without it, stop and tell the user what you could not do.")
	args = tool_call.get("args") or {}
	# models take a refusal for one file as one for its folder, or for every request
	return (f"The user did not give you access to {describe_item(args.get('app'), args.get('item'))}."
	        " Stop here and tell the user what you could not do. This answer only counts until the user's next message:"
	        " if that asks for something outside the scope, be it this item again or another one in the same folder"
	        f" or app, call {REQUEST_ACCESS_TOOL_NAME} for it right away.")


def answer_denied_calls(tool_calls, user_text: str) -> list[ToolMessage]:
	"""Answer the calls the user did not confirm.

	Only a plain Cancel marks them as denied. A message typed instead steers the
	agent, and may well ask for the very same call, e.g. "yes, go ahead".
	"""
	if user_text != '':
		steering = (f"The user denied the tool call. The user said: '{user_text}'."
		            " Continue assisting and adapt the tool call to follow the user's instructions.")
		additional_kwargs = {}
	else:
		steering = None
		additional_kwargs = {OUTCOME_KEY: OUTCOME_DENIED}
	return [
		ToolMessage(
			content=steering or _denied_content(tool_call),
			tool_call_id=tool_call["id"],
			name=tool_call["name"],
			status="error",
			additional_kwargs=additional_kwargs,
		)
		for tool_call in tool_calls
	]


def _call_key(tool_call) -> tuple[str, str]:
	args = tool_call.get("args") or {}
	if tool_call["name"] == REQUEST_ACCESS_TOOL_NAME:
		# the reason is worded anew each time, the request is the same
		args = {"app": args.get("app"), "item": args.get("item")}
	return tool_call["name"], json.dumps(args, sort_keys=True, default=str)


def find_repeated_calls(messages: Sequence[BaseMessage]) -> dict[str, str]:
	"""The pending calls of the last message that repeat a call made since the user
	last wrote, which was denied, failed :data:`MAX_IDENTICAL_FAILURES` times or was
	already turned away as a repeat -- by call id, with what happened to it.

	A call repeats another when tool and arguments are the same, except for the reason
	of an access request. A new message from the user starts over, as it may change
	what the calls are for.
	"""
	start = 0
	for i in range(len(messages) - 1, -1, -1):
		if isinstance(messages[i], HumanMessage):
			start = i + 1
			break
	keys_by_id = {}
	outcomes: dict[tuple[str, str], Counter] = {}
	for message in messages[start:-1]:
		if isinstance(message, AIMessage):
			for tool_call in message.tool_calls:
				keys_by_id[tool_call["id"]] = _call_key(tool_call)
		elif isinstance(message, ToolMessage):
			if message.name == REQUEST_ACCESS_TOOL_NAME:
				# the user may have just granted access, so calls refused before may run now
				for seen in outcomes.values():
					seen.pop(OUTCOME_OUT_OF_SCOPE, None)
			outcome = message.additional_kwargs.get(OUTCOME_KEY)
			key = keys_by_id.get(message.tool_call_id)
			if outcome is not None and key is not None:
				outcomes.setdefault(key, Counter())[outcome] += 1

	repeated = {}
	for tool_call in getattr(messages[-1], "tool_calls", None) or []:
		seen = outcomes.get(_call_key(tool_call))
		if seen is None:
			continue
		if seen[OUTCOME_BLOCKED]:
			repeated[tool_call["id"]] = OUTCOME_BLOCKED
		elif seen[OUTCOME_DENIED]:
			repeated[tool_call["id"]] = OUTCOME_DENIED
		elif seen[OUTCOME_FAILED] >= MAX_IDENTICAL_FAILURES or seen[OUTCOME_OUT_OF_SCOPE] >= MAX_IDENTICAL_FAILURES:
			repeated[tool_call["id"]] = OUTCOME_FAILED
	return repeated


def _answer_repeated_calls(state, last_turn: bool = False) -> list[ToolMessage]:
	"""Answer every pending call, since an unanswered one breaks the next turn.
	Calls in the same batch that are no repeats are not run either, as they may
	depend on the ones that are.
	"""
	repeated = find_repeated_calls(state["messages"])
	answers = []
	for tool_call in state["messages"][-1].tool_calls:
		outcome = repeated.get(tool_call["id"])
		if outcome is None:
			content = "Not run, as it was requested together with a call that was not run either."
			additional_kwargs = {}
		else:
			reason = "was denied by the user" if outcome == OUTCOME_DENIED else "has failed repeatedly"
			if last_turn:
				content = (f"Not run: this exact call {reason} earlier in this conversation. No tools are available"
				           " any more: tell the user what could not be done and why, without naming tools.")
			else:
				content = (f"Not run: this exact call {reason} earlier in this conversation. Do not make it again;"
				           " tell the user what could not be done.")
			additional_kwargs = {OUTCOME_KEY: OUTCOME_BLOCKED}
		answers.append(ToolMessage(
			content=content,
			tool_call_id=tool_call["id"],
			name=tool_call["name"],
			status="error",
			additional_kwargs=additional_kwargs,
		))
	return answers


def answer_repeated_calls(state) -> dict:
	return {"messages": _answer_repeated_calls(state)}


def model_for_turn(state, bound_model, make_unbound_model) -> tuple[Any, dict]:
	"""The model for the agent's next turn, and the state update that goes with it.

	Without tools, once :func:`stop_repeated_calls` withheld them, and only for that
	one turn.
	"""
	if state.get("tools_withheld"):
		return make_unbound_model(), {"tools_withheld": False}
	return bound_model, {}


def stop_repeated_calls(state) -> dict:
	return {"messages": _answer_repeated_calls(state, last_turn=True), "tools_withheld": True}

def create_tool_node_with_fallback(tools: list) -> dict:
	return ToolNode(tools).with_fallbacks(
		[RunnableLambda(handle_tool_error)], exception_key="error"
	)

def answer_out_of_scope_calls(tool_calls, problems: dict[str, str]) -> list[ToolMessage]:
	"""Answer every pending call when some are outside the scope.

	The others are not run either: they may depend on the ones that are not, and
	one of them may need a confirmation that the user would then be asked for
	about a batch that cannot run as a whole. Their answer says so, so the model
	does not take them for refused too.
	"""
	answers = []
	for tool_call in tool_calls:
		problem = problems.get(tool_call["id"])
		answers.append(ToolMessage(
			content=problem if problem is not None else (
				"Not run yet, only because it was requested together with a call outside the scope;"
				" this call itself was not refused. Call it again if you still need it."
			),
			tool_call_id=tool_call["id"],
			name=tool_call["name"],
			status="error",
			# so the same call is not tried over and over, until the agent asks for access
			additional_kwargs={OUTCOME_KEY: OUTCOME_OUT_OF_SCOPE} if problem is not None else {},
		))
	return answers


async def get_graph(
	call_model,
	tools,
	checkpointer,
	policy: ConfirmationPolicy = ConfirmationPolicy(),
	scope_check: Callable[[Any, dict], Awaitable[str | None]] | None = None,
) -> tuple[CompiledStateGraph, CallClassifications]:
	"""Build the agent graph, along with the :class:`CallClassifications` that its
	routing writes to.

	``scope_check`` takes a tool and the arguments of a call to it and returns why
	the call is outside the scope of the agent, or None if it may run.
	"""
	tools_by_name = {tool.name: tool for tool in tools}
	classifications = CallClassifications(policy)

	# Define a new graph
	workflow = StateGraph(AgentState)

	# Define the two nodes we will cycle between
	workflow.add_node("agent", call_model)
	workflow.add_node(AUTO_TOOLS_NODE, create_tool_node_with_fallback(tools))
	workflow.add_node(CONFIRM_TOOLS_NODE, create_tool_node_with_fallback(tools))
	workflow.add_node(REPEATED_CALLS_NODE, answer_repeated_calls)
	workflow.add_node(STOP_REPEATED_CALLS_NODE, stop_repeated_calls)

	async def find_out_of_scope_calls(state: AgentState) -> dict[str, str]:
		"""Why each pending call that is outside the scope may not run, by call id"""
		if scope_check is None:
			return {}
		tool_calls = state["messages"][-1].tool_calls
		checked = await asyncio.gather(*(
			scope_check(tools_by_name[tc["name"]], tc.get("args") or {})
			for tc in tool_calls if tc["name"] in tools_by_name
		))
		known = [tc for tc in tool_calls if tc["name"] in tools_by_name]
		return {tc["id"]: problem for tc, problem in zip(known, checked) if problem is not None}

	async def answer_out_of_scope(state: AgentState) -> dict:
		problems = await find_out_of_scope_calls(state)
		return {"messages": answer_out_of_scope_calls(state["messages"][-1].tool_calls, problems)}

	workflow.add_node(OUT_OF_SCOPE_NODE, answer_out_of_scope)

	# Set the entrypoint as `agent`
	# This means that this node is the first one called
	workflow.set_entry_point("agent")

	async def classify_one(tool_call) -> CallClassification | None:
		"""Classify a single pending call, or None if there is nothing to classify.

		The hooks may hit the network, so run them against each other rather than
		one after the other.
		"""
		tool = tools_by_name.get(tool_call["name"])
		if tool is None:
			# The model named a tool that does not exist. Neither node can run it --
			# both hold the same list -- so the call reaches nobody, and the node's
			# error handler hands the model its mistake to correct on the next turn.
			# Asking the user to confirm it would be asking about something that
			# cannot happen, so it is left out of the reckoning entirely.
			return None
		if is_always_allowed(tool):
			return ALLOWED_CALL
		call_args = tool_call.get("args") or {}
		failed: set[str] = set()
		radius, destroys, reversibility, item_count = await asyncio.gather(
			classify_tool_call(tool, call_args, failed=failed),
			classify_destructive(tool, call_args, failed=failed),
			classify_reversibility(tool, call_args, failed=failed),
			classify_item_count(tool, call_args, policy.count_limit, failed=failed),
		)
		return CallClassification(
			radius, destroys, reversibility, item_count, is_always_confirmed(tool), unchecked=frozenset(failed),
		)

	async def classify_pending_calls(state: AgentState) -> list[CallClassification]:
		"""What the hooks make of each pending tool call.

		The calls are classified against each other -- a batch of them would
		otherwise pay for every lookup in series before any tool runs -- and logged
		and recorded afterwards, so that stays in the model's order.
		"""
		tool_calls = state["messages"][-1].tool_calls
		classified = await asyncio.gather(*(classify_one(tc) for tc in tool_calls))

		calls = []
		for tool_call, classification in zip(tool_calls, classified):
			if classification is None:
				print(f"Tool call: {tool_call['name']} -> no such tool, leaving it to the tool node to report")
				continue
			item_count = '?' if classification.item_count is None else classification.item_count
			print(f"Tool call: {tool_call['name']} -> impulse radius {classification.radius.name}"
			      f", {classification.reversibility.name.lower()}, {item_count} items"
			      f"{', destroys something' if classification.destroys else ''}"
			      f"{', always confirmed' if classification.always else ''}"
			      f"{', always allowed' if classification.allowed else ''}"
			      f"{', could not check ' + '/'.join(sorted(classification.unchecked)) if classification.unchecked else ''}")
			classifications.record(tool_call, classification)
			calls.append(classification)
		return calls

	async def label_pending_calls(state: AgentState) -> None:
		"""Record what each pending call is confirmed under.

		Only run once the batch is known to be confirmed: a label may cost a lookup,
		and a call that runs right away is never shown to anybody.
		"""
		tool_calls = state["messages"][-1].tool_calls
		labels = await asyncio.gather(*(
			describe_tool_call(tools_by_name.get(tc["name"]), tc.get("args") or {})
			for tc in tool_calls
		))
		for tool_call, call_labels in zip(tool_calls, labels):
			highlighted = highlighted_arguments(tools_by_name.get(tool_call["name"]), tool_call.get("args") or {})
			classifications.record_labels(tool_call, call_labels, highlighted)

	async def route_tools(state: AgentState):
		next_node = tools_condition(state)
		# If no tools are invoked, return to the user
		if next_node == END:
			return END
		repeated = find_repeated_calls(state["messages"])
		if repeated:
			print(f"Not running repeated calls: {repeated}")
			if OUTCOME_BLOCKED in repeated.values():
				return STOP_REPEATED_CALLS_NODE
			return REPEATED_CALLS_NODE
		# before asking the user: a call that cannot run is not worth a confirmation
		out_of_scope = await find_out_of_scope_calls(state)
		if out_of_scope:
			names = {tc["id"]: tc["name"] for tc in state["messages"][-1].tool_calls}
			print(f"Not running calls outside the scope: {[(names.get(call_id), problem) for call_id, problem in out_of_scope.items()]}")
			return OUT_OF_SCOPE_NODE
		reasons = policy.reasons(await classify_pending_calls(state))
		if reasons:
			print(f"Asking the user: {'; '.join(reasons)}")
			await label_pending_calls(state)
			return CONFIRM_TOOLS_NODE
		return AUTO_TOOLS_NODE

	workflow.add_conditional_edges(
		"agent", route_tools, [AUTO_TOOLS_NODE, CONFIRM_TOOLS_NODE, REPEATED_CALLS_NODE, STOP_REPEATED_CALLS_NODE, OUT_OF_SCOPE_NODE, END]
	)
	workflow.add_edge(AUTO_TOOLS_NODE, "agent")
	workflow.add_edge(CONFIRM_TOOLS_NODE, "agent")
	workflow.add_edge(REPEATED_CALLS_NODE, "agent")
	workflow.add_edge(STOP_REPEATED_CALLS_NODE, "agent")
	workflow.add_edge(OUT_OF_SCOPE_NODE, "agent")

	# Now we can compile and visualize our graph
	graph = workflow.compile(
		checkpointer=checkpointer,
		interrupt_before=[CONFIRM_TOOLS_NODE],
		debug=False
	)

	return graph, classifications
