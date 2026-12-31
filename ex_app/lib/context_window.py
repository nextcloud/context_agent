# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fitting a conversation into the language model's context window

The context window of the model behind the TaskProcessing provider is unknown, so the
request is fitted into a budget the admin can configure. Sizes are estimated from
characters, as there is no tokenizer for the unknown model either.

The instructions, the tool descriptions and the summary of the earlier turns are sent
with every request, so they come off the budget first. The conversation gets the rest:

- The current turn (from the user's latest message on) is sent in full, as the model
  needs every tool result of it to finish its work, except that a single tool result
  gets no more than half the budget. Only if the turn on its own outgrows the budget
  are its earlier tool results shortened and the budget is shared out among the tool
  results the model has not answered yet. If that is not enough, tool results are left
  out, oldest first, as a request over the budget is likely to fail altogether.
- For opted-in tools, remember the initial display limit by message id.
  With recall enabled, size earlier turns using these limits before applying pressure.
  Pressure can still shorten the result further or remove its turn.
- If the conversation does not fit, tool results of earlier turns are shortened, keeping
  their beginning and their end, oldest turn first, until it does.
- If the conversation still does not fit, whole turns are dropped, oldest first, so a
  tool call is never separated from its result. The caller summarizes them. Of the
  remaining turns, only the tool results that still do not fit are shortened.
"""
import json
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, BaseMessage

from ex_app.lib.nc_model import extract_file_ids, extract_text_content
from ex_app.lib.result_recall import numbered_rows, uniform_series

# Rough average for the languages and JSON the model gets to see
CHARS_PER_TOKEN = 4

CONTEXT_BUDGET_SETTING_ID = 'context_budget'
# In tokens. With all tools enabled, their descriptions alone take up more than 20000.
DEFAULT_CONTEXT_BUDGET = 40000
# The conversation gets at least this much, whatever the rest of the request takes up
MIN_CONTEXT_BUDGET = 2000

# Once the budget is exceeded, the conversation is trimmed down to this share of it.
# Trimming further than needed leaves room for the next turns, so the conversation
# is not summarized again on every turn.
TRIM_TARGET = 0.6

# Tool results of earlier turns are shortened to this many characters, once the conversation does not fit
OLD_TOOL_OUTPUT_MAX_LENGTH = 2000

# Room reserved for the marker that replaces the omitted part
MARKER_RESERVE = 160


def _omission_hint(tool_name: str | None, can_refetch: bool) -> str:
	if not can_refetch:
		# Calling the tool again would give the same result, shortened the same way
		return '; the result is too large to be shown in full'
	if not tool_name:
		return ''
	return f'; call {tool_name} again if you need the omitted part'


def _measure(value, path: tuple, lists: list) -> int:
	"""The length of json.dumps(value, ensure_ascii=False), without serializing it as a whole

	Collects (size, list, item sizes, path) for every list of two or more items, where path holds
	(id of the enclosing list, index in it) for each list the value sits in.
	"""
	if isinstance(value, list):
		sizes = [_measure(item, (*path, (id(value), i)), lists) for i, item in enumerate(value)]
		size = 2 + sum(sizes) + 2 * max(len(sizes) - 1, 0)
		if len(sizes) >= 2:
			lists.append((size, value, sizes, path))
		return size
	if isinstance(value, dict):
		size = 2 + 2 * max(len(value) - 1, 0)
		for key, item in value.items():
			size += len(json.dumps(key, ensure_ascii=False)) + 2 + _measure(item, path, lists)
		return size
	return len(json.dumps(value, ensure_ascii=False))


def _keep_ends(sizes: list[int], budget: int) -> tuple[int, int]:
	"""How many items to keep from the start and from the end of a list so they fit into budget"""
	used = 2
	i, j = 0, len(sizes) - 1
	while i <= j and used + sizes[i] + 2 <= budget * 2 // 3:
		used += sizes[i] + 2
		i += 1
	while j >= i and used + sizes[j] + 2 <= budget:
		used += sizes[j] + 2
		j -= 1
	return i, len(sizes) - 1 - j


def _truncate_json(text: str, max_chars: int, tool_name: str | None, can_refetch: bool) -> str | None:
	"""Shorten the lists in a JSON value by leaving out items in their middle, so the result is still valid JSON

	Tools often answer with an object that carries its items in a field, e.g. {"tickets": [...], "count": 10},
	possibly nested deeper. Cutting such a result by characters would leave invalid JSON, so:
	if the compact form fits, it is returned as it is. Otherwise the largest list is shortened, only as much
	as needed, then the next largest, until the result fits. Lists inside items that were left out are
	skipped, and every list keeps at least one item. Everything else is kept.
	Returns None if the text is not JSON, or shortening its lists is not enough.
	"""
	try:
		data = json.loads(text)
		lists: list = []
		total = _measure(data, (), lists)
		# Items kept of each shortened list, by their index before shortening
		kept: dict[int, set[int]] = {}
		# A list is larger than every list inside it, so lists are shortened before the ones inside them
		for size, items, sizes, path in sorted(lists, key=lambda entry: entry[0], reverse=True):
			if total <= max_chars:
				break
			if any(list_id in kept and index not in kept[list_id] for list_id, index in path):
				# The list is inside an item that has been left out
				continue
			head, tail = _keep_ends(sizes, max_chars - (total - size) - MARKER_RESERVE)
			if head + tail == 0:
				# Keep the first item, the lists inside it may still be shortened
				head = 1
			omitted = len(items) - head - tail
			marker = f'… {omitted} of {len(items)} items omitted{_omission_hint(tool_name, can_refetch)} …'
			new_size = 2 + sum(sizes[:head]) + sum(sizes[len(sizes) - tail:]) + 2 * (head + tail) \
				+ len(json.dumps(marker, ensure_ascii=False))
			if new_size >= size:
				continue
			kept[id(items)] = set(range(head)) | set(range(len(items) - tail, len(items)))
			items[:] = [*items[:head], marker, *items[len(items) - tail:]]
			total += new_size - size
		if total > max_chars:
			return None
		return json.dumps(data, ensure_ascii=False)
	except (ValueError, TypeError, RecursionError):
		# Nesting deeper than Python's recursion limit is cut by characters instead
		return None


def truncate_text(text: str, max_chars: int, tool_name: str | None = None, can_refetch: bool = True) -> str:
	"""Shorten a text to about max_chars, keeping its beginning and its end

	The end is often where the answer is, e.g. the latest entries of a list. The lists in JSON,
	at any depth, are shortened by leaving out whole items. The marker says how much was left out and,
	given the tool's name, that the model can call the tool again to see all of it.
	With can_refetch=False it says that the result is too large instead, for results
	that would come back shortened the same way.
	"""
	if len(text) <= max_chars:
		return text

	truncated = _truncate_json(text, max_chars, tool_name, can_refetch)
	if truncated is not None:
		return truncated

	keep = max(max_chars - MARKER_RESERVE, 0)
	head_len = keep * 2 // 3
	tail_len = keep - head_len
	head = text[:head_len]
	tail = text[len(text) - tail_len:] if tail_len > 0 else ''
	# Cut at line boundaries if there is one close by
	newline = head.rfind('\n')
	if newline >= head_len * 0.8:
		head = head[:newline + 1]
	newline = tail.find('\n')
	if 0 <= newline < tail_len * 0.2:
		tail = tail[newline + 1:]

	omitted = len(text) - len(head) - len(tail)
	return f'{head}\n[… {omitted} of {len(text)} characters omitted{_omission_hint(tool_name, can_refetch)}]\n{tail}'


def message_size(message: BaseMessage) -> int:
	"""The size of a message in characters, as it is sent to the model"""
	size = len(json.dumps(message.content, ensure_ascii=False))
	if isinstance(message, AIMessage) and message.tool_calls:
		size += len(json.dumps(message.tool_calls, ensure_ascii=False, default=str))
	return size


def _turn_size(turn: list[BaseMessage]) -> int:
	return sum(message_size(message) for message in turn)


def split_turns(messages: list[BaseMessage]) -> list[list[BaseMessage]]:
	"""Split a conversation into turns, each starting with a message of the user"""
	turns: list[list[BaseMessage]] = []
	for message in messages:
		if message.type == 'human' or not turns:
			turns.append([])
		turns[-1].append(message)
	return turns


def _truncate_tool_message(message: BaseMessage, max_chars: int, can_refetch: bool = True) -> BaseMessage:
	if message.type != 'tool' or not isinstance(message.content, str) or message_size(message) <= max_chars:
		return message
	limit = max_chars
	# Escaping makes a message larger than its text, so it can take a second round
	for _ in range(2):
		content = truncate_text(message.content, limit, getattr(message, 'name', None), can_refetch)
		truncated = message.model_copy(update={'content': content})
		excess = message_size(truncated) - max_chars
		if excess <= 0:
			break
		limit -= excess
	return truncated


def _omit_tool_message(message: BaseMessage, can_refetch: bool = True) -> BaseMessage:
	"""Leave out a tool result, keeping the message, as every tool call needs its result"""
	hint = _omission_hint(getattr(message, 'name', None), can_refetch)
	omitted = message.model_copy(update={'content': f'[… result omitted to stay within the context window{hint}]'})
	return omitted if message_size(omitted) < message_size(message) else message


def _shorten_until_fits(
		turns: list[list[BaseMessage]], fixed_size: int, budget_chars: int,
		visible: list[list[BaseMessage]],
) -> tuple[list[list[BaseMessage]], list[int], int]:
	"""Shorten the tool results of earlier turns until they fit into the budget along with fixed_size

	The tool results of the latest turns are the ones most likely to be needed again, so the
	oldest are shortened first. Returns the turns, their sizes and the total size, which is
	still over the budget if shortening all of them is not enough.
	"""
	# Use the original turn when applying stronger pressure, avoiding nested omission markers.
	shortened = list(visible)
	sizes = [_turn_size(turn) for turn in visible]
	total = sum(sizes) + fixed_size
	for i, turn in enumerate(turns):
		if total <= budget_chars:
			break
		shortened[i] = [
			shown if shown is not original and message_size(shown) <= OLD_TOOL_OUTPUT_MAX_LENGTH
			else _truncate_tool_message(original, OLD_TOOL_OUTPUT_MAX_LENGTH, can_refetch=shown is original)
			for original, shown in zip(turn, visible[i])
		]
		total -= sizes[i]
		sizes[i] = _turn_size(shortened[i])
		total += sizes[i]
	return shortened, sizes, total


def _share_out(sizes: list[int], total: int, floor: int, ceiling: int) -> list[int]:
	"""Share out a number of characters among texts of the given sizes

	What a small text does not need of its share goes to the larger ones. No text gets
	less than floor, so many texts together can still exceed the total.
	"""
	shares = [0] * len(sizes)
	remaining = total
	smallest_first = sorted(range(len(sizes)), key=lambda i: sizes[i])
	for n, i in enumerate(smallest_first):
		shares[i] = min(max(remaining // (len(sizes) - n), floor), ceiling)
		remaining -= min(sizes[i], shares[i])
	return shares


def _compact_current_turn(
		turn: list[BaseMessage], budget_chars: int, caps: dict[str, int], previous: dict[str, int],
		sources: set[str],
) -> list[BaseMessage]:
	# A single tool result must not take up the whole budget
	max_result_chars = budget_chars // 2

	capped = []
	for message in turn:
		limit = max_result_chars
		eligible = (message.type == 'tool' and message.name in sources and message.id
		            and getattr(message, 'status', None) != 'error' and isinstance(message.content, str))
		if eligible and message.id in previous:
			limit = min(limit, previous[message.id])
		elif eligible and message_size(message) > budget_chars:
			# Keep the normal preview for variable data. A smaller first view is
			# reserved for repetitions with a single consecutive record number.
			eligible = numbered_rows(message.content)
			if eligible and uniform_series(message.content):
				limit = OLD_TOOL_OUTPUT_MAX_LENGTH
		shown = _truncate_tool_message(message, limit, can_refetch=False)
		if eligible and shown is not message:
			caps[message.id] = limit
		capped.append(shown)
	if _turn_size(capped) <= budget_chars:
		return capped
	# Temporary cuts under parallel tool pressure are not durable limits.
	caps.clear()
	# The earlier tool results of the turn, which the model has already seen, are shortened
	last_ai = max((i for i, message in enumerate(turn) if message.type == 'ai'), default=-1)
	compacted = [
		_truncate_tool_message(message, OLD_TOOL_OUTPUT_MAX_LENGTH) if i < last_ai else message
		for i, message in enumerate(turn)
	]
	pending = [i for i, message in enumerate(compacted) if i > last_ai and message.type == 'tool']
	pending_sizes = [message_size(compacted[i]) for i in pending]
	# The earlier tool results are left out, oldest first, if there is no room for the pending ones otherwise
	needed = sum(min(size, OLD_TOOL_OUTPUT_MAX_LENGTH) for size in pending_sizes)
	used = _turn_size(compacted) - sum(pending_sizes)
	for i, message in enumerate(compacted):
		if used + needed <= budget_chars:
			break
		if i < last_ai and message.type == 'tool':
			compacted[i] = _omit_tool_message(message)
			used -= message_size(message) - message_size(compacted[i])
	# The tool results the model has not answered yet share what is left of the budget
	shares = _share_out(pending_sizes, max(budget_chars - used, 0), OLD_TOOL_OUTPUT_MAX_LENGTH, max_result_chars)
	for i, share in zip(pending, shares):
		compacted[i] = _truncate_tool_message(compacted[i], share, can_refetch=False)
	# Rather than going over the budget, the pending ones are left out as well, oldest first
	total = _turn_size(compacted)
	for i in pending:
		if total <= budget_chars:
			break
		omitted = _omit_tool_message(compacted[i], can_refetch=False)
		total -= message_size(compacted[i]) - message_size(omitted)
		compacted[i] = omitted
	return compacted


@dataclass
class ContextSelection:
	# Turns that do not fit anymore, to be summarized
	dropped: list[BaseMessage]
	# The rest of the conversation, unchanged, to be kept in the state
	kept: list[BaseMessage]
	# The rest of the conversation as it is sent to the model, with shortened tool results
	model_messages: list[BaseMessage]
	# Only limits, never a second copy of tool output in the checkpoint
	tool_result_caps: dict[str, int] = field(default_factory=dict)


def conversation_budget(budget_tokens: int, reserved_chars: int = 0) -> int:
	"""What is left of the budget for the conversation, in characters

	reserved_chars is the size of what is sent along with the conversation.
	"""
	return max(budget_tokens * CHARS_PER_TOKEN - reserved_chars, MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN)


def select_context(
		messages: list[BaseMessage], budget_tokens: int, reserved_chars: int = 0,
		previous_caps: dict[str, int] | None = None, recall_sources: set[str] | None = None,
) -> ContextSelection:
	"""Pick the part of the conversation that is sent to the model

	Together with the reserved_chars sent along with it, it stays within the budget, unless
	the current turn outgrows it without its tool results or less than the minimum is left.
	"""
	budget_chars = conversation_budget(budget_tokens, reserved_chars)
	turns = split_turns(list(messages))
	if not turns:
		return ContextSelection([], [], [])

	older, current = turns[:-1], turns[-1]
	caps: dict[str, int] = {}
	previous = dict(previous_caps or {})
	current_compacted = _compact_current_turn(current, budget_chars, caps, previous, recall_sources or set())
	current_size = _turn_size(current_compacted)

	# Once an oversized result becomes history, use the usual old-result ceiling.
	# Never expand it later, even when the available space grows.
	visible = older
	if previous:
		for turn in older:
			for m in turn:
				if m.id in previous and message_size(m) > budget_chars:
					previous[m.id] = min(previous[m.id], OLD_TOOL_OUTPUT_MAX_LENGTH)
		visible = [
			[_truncate_tool_message(m, previous[m.id], can_refetch=False) if m.id in previous else m for m in turn]
			for turn in older
		]
	older_compacted, sizes, total = _shorten_until_fits(older, current_size, budget_chars, visible)
	first_kept = 0
	if total > budget_chars:
		while first_kept < len(older) and total > budget_chars * TRIM_TARGET:
			total -= sizes[first_kept]
			first_kept += 1
		# The dropped turns made room, so only what the remaining turns still need is shortened. This is
		# what the next step makes of them as well, so a tool result is not shortened in one request and
		# sent in full in the next.
		older_compacted, _, _ = _shorten_until_fits(older[first_kept:], current_size, budget_chars, visible[first_kept:])

	selection = ContextSelection(
		dropped=[message for turn in older[:first_kept] for message in turn],
		kept=[message for turn in older[first_kept:] for message in turn] + current,
		model_messages=[message for turn in older_compacted for message in turn] + current_compacted,
		tool_result_caps=caps,
	)
	if previous:
		for index, (message, shown) in enumerate(zip(selection.kept, selection.model_messages)):
			if message.id and message.id in previous:
				limit = previous[message.id]
				if index < len(selection.kept) - len(current) and message_size(shown) <= OLD_TOOL_OUTPUT_MAX_LENGTH:
					limit = min(limit, OLD_TOOL_OUTPUT_MAX_LENGTH)
				caps.setdefault(message.id, limit)
	return selection


def render_transcript(messages: list[BaseMessage], max_chars: int) -> str:
	"""Write out a part of the conversation as plain text, for it to be summarized"""
	lines = []
	for message in messages:
		if message.type == 'human':
			line = 'User: ' + extract_text_content(message.content)
			file_ids = extract_file_ids(message.content)
			if file_ids:
				line += f' [attached files with the ids {", ".join(str(file_id) for file_id in file_ids)}]'
			lines.append(line)
		elif message.type == 'ai':
			text = extract_text_content(message.content)
			if text:
				lines.append('Assistant: ' + text)
			for tool_call in getattr(message, 'tool_calls', None) or []:
				lines.append(f'Assistant called the tool {tool_call["name"]} with {json.dumps(tool_call.get("args"), ensure_ascii=False, default=str)}')
		elif message.type == 'tool':
			content = message.content if isinstance(message.content, str) else extract_text_content(message.content)
			lines.append(f'Result of {getattr(message, "name", None) or "the tool"}: ' + truncate_text(content, OLD_TOOL_OUTPUT_MAX_LENGTH))
	return truncate_text('\n\n'.join(lines), max_chars)


def render_transcripts(messages: list[BaseMessage], max_chars: int, max_count: int) -> list[str]:
	"""Write out a part of the conversation as plain texts of at most max_chars each, for it to be summarized in steps

	Turns are kept whole, so nothing is cut out of the middle, unless a single turn is longer
	than max_chars. If there are more texts than max_count, only the latest ones are returned,
	as the oldest turns matter the least.
	"""
	transcripts: list[str] = []
	for turn in split_turns(messages):
		rendered = render_transcript(turn, max_chars)
		if transcripts and len(transcripts[-1]) + 2 + len(rendered) <= max_chars:
			transcripts[-1] += '\n\n' + rendered
		else:
			transcripts.append(rendered)
	return transcripts[-max_count:]
