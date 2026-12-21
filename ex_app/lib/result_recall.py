# SPDX-FileCopyrightText: 2026 Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded lookups in original tool messages retained in the current conversation."""
import json
import re
from itertools import islice
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime

from ex_app.lib.all_tools.lib.impulse import always_allow

RECALL_NAME = "recall_tool_result"
MAX_QUERY = 128
MAX_EXCERPT = 400


def _excerpt(text: str, start: int, end: int) -> str:
	# Prefer a whole line. Keep the match even in a long line or compact JSON.
	left = max(0, start - (MAX_EXCERPT - (end - start)) // 2)
	left = max(left, text.rfind('\n', left, start) + 1)
	right = text.find('\n', end, left + MAX_EXCERPT)
	if right == -1:
		right = left + MAX_EXCERPT
	return text[left:right]


def recall_result(state, sources: set[str], query: str, source: str = '', occurrence: int = 1, *, unique=False) -> dict:
	"""Count literal matches from the newest retained result, in document order per result."""
	query = query.strip()
	if not 2 <= len(query) <= MAX_QUERY or '\n' in query or '\r' in query or not 1 <= occurrence <= 100:
		return {'error': 'Use a single line of 2 to 128 characters and occurrence 1 to 100.'}
	# Do not match an identifier inside a longer identifier, e.g. ticket 12 in ticket 123.
	pattern = re.compile(r'(?<!\w)' + re.escape(query) + r'(?!\w)', re.IGNORECASE)
	result = None
	caps = state.get('tool_result_caps', {})
	for message in reversed(state['messages']):
		if message.type != 'tool' or message.id not in caps or message.name not in sources:
			continue
		if source and source != message.name:
			continue
		if not isinstance(message.content, str) or getattr(message, 'status', None) == 'error':
			continue
		for match in pattern.finditer(message.content):
			if result is not None:
				return {'error': 'Ambiguous reference.'}
			occurrence -= 1
			if occurrence == 0:
				result = {
					'source': message.name, 'offset': match.start(),
					'excerpt': _excerpt(message.content, match.start(), match.end()),
				}
				if not unique:
					return result
	if result is not None:
		return result
	return {'error': 'No such match in retained shortened results. Try another literal phrase.'}


def make_recall_tool(sources: set[str]):
	@tool
	@always_allow
	def recall_tool_result(query: str, runtime: ToolRuntime, source: str = '', occurrence: int = 1) -> dict:
		"""Read missing details from shortened tool results in this chat. Search one exact phrase or ID,
		ignoring case. Optional source is a tool name. Occurrence starts at 1, newest result first.
		Returns a historical excerpt, not current data. Never repeats the original action.
		"""
		return recall_result(runtime.state, sources, query, source, occurrence)

	return recall_tool_result


# Literal numbered references such as "Ticket 12", "INC-123" or "Auftrag #42".
_REFERENCE = re.compile(r'(?<!\w)[^\W\d_][\w.]{1,30}[ #:-]{1,3}\d{1,12}(?!\w)')


def numbered_rows(text: str) -> bool:
	"""Recognize a small sample of consecutive rows with a common label and distinct numbers."""
	rows = text[:4096].splitlines()[:5]
	if len(rows) < 4:
		return False
	# Allow one header. Repeated labels alone (e.g. a report number) do not qualify.
	keys = []
	for row in rows[-4:]:
		fields = (m.group().casefold() for m in _REFERENCE.finditer(row))
		keys.append({re.sub(r'\d+$', '', field): field for field in fields})
	return any(len({row.get(label) for row in keys}) == 4 and all(label in row for row in keys)
	           for label in keys[0])


def uniform_series(text: str) -> bool:
	"""Only shorten earlier if complete records differ solely in a consecutive counter."""
	if len(text) > 256_000:
		return False
	rows = text.splitlines()
	if len(rows) < 4 or len(rows[0]) > MAX_EXCERPT:
		return False
	first = rows[0]
	for match in _REFERENCE.finditer(first):
		digits = re.search(r'\d+$', match.group()).group()
		head, tail = first[:match.end() - len(digits)], first[match.end():]
		start = int(digits)
		def expected(i):
			return head + str(start + i).zfill(len(digits)) + tail
		# A tool may itself stop mid-line. The preview includes that final fragment.
		if not expected(len(rows) - 1).startswith(rows[-1]):
			continue
		if all(row == expected(i) for i, row in enumerate(rows[:-1])):
			return True
	return False


def _unique_keyword(state, sources, question):
	"""When no ID was given, use at most one unambiguous literal row from a bounded search."""
	caps = state['tool_result_caps']
	texts = [m.content for m in state['messages'] if m.id in caps and m.name in sources and isinstance(m.content, str)]
	if sum(map(len, texts)) > 256_000 or not all(map(numbered_rows, texts)):
		return None
	# A word inside a hyphenated name is not a standalone search term.
	tokens = re.finditer(r'(?<![\w-])[^\W\d_]{5,64}(?![\w-])', question)
	words = dict.fromkeys(m.group().casefold() for m in islice(tokens, 8))
	match = None
	for word in words:
		row = recall_result(state, sources, word, unique=True)
		if 'excerpt' not in row or not _REFERENCE.search(row['excerpt']):
			continue
		if match and (match[1]['source'], match[1]['excerpt']) != (row['source'], row['excerpt']):
			return None
		match = word, row
	return match


def _already_visible(result, visible):
	"""Only the current model view counts. A previous excerpt may have been dropped."""
	for message in visible:
		if message.type != 'tool' or not isinstance(message.content, str) or message.status == 'error':
			continue
		if message.name == result['source'] and result['excerpt'] in message.content:
			return True
		if message.name == RECALL_NAME:
			try:
				prior = json.loads(message.content)
			except (ValueError, RecursionError):
				continue  # Truncated tool response
			if (isinstance(prior, dict) and prior.get('source') == result['source']
			        and prior.get('excerpt') == result['excerpt']):
				return True
	return False


def recall_references(state, sources: set[str], question: str, visible=()) -> list:
	"""Append a local tool exchange for explicit, unique IDs. Never replay the source action."""
	if not state.get('tool_result_caps'):
		return []
	calls, results = [], []
	# Don't interpret the suffix of a compound name like delivery-report-268 as an ID.
	refs = (m for m in _REFERENCE.finditer(question) if not m.start() or question[m.start() - 1] != '-')
	queries = {m.group().casefold(): m.group() for m in islice(refs, 4)}
	hits = []
	for query in queries.values():
		result = recall_result(state, sources, query, unique=True)
		if 'excerpt' in result:
			hits.append((query, result))
	if not queries:
		match = _unique_keyword(state, sources, question)
		if match:
			hits.append(match)
	seen = set()
	for query, result in hits:
		key = result['source'], result['excerpt']
		if key in seen or _already_visible(result, visible):
			continue
		seen.add(key)
		call_id = f'recall_{uuid4().hex}'
		calls.append({'name': RECALL_NAME, 'id': call_id, 'args': {'query': query}})
		results.append(ToolMessage(
			name=RECALL_NAME, tool_call_id=call_id, content=json.dumps(result, ensure_ascii=False),
		))
	if not calls:
		return []
	return [AIMessage(content='', tool_calls=calls, additional_kwargs={'local_recall': True}), *results]


def recall_for_turn(messages, caps, sources, visible=()):
	"""Only a new user question or a newly capped batch can trigger automatic recall."""
	question = next((m for m in reversed(messages) if m.type == 'human'), None)
	if question is None or not isinstance(question.content, str):
		return []
	if messages[-1].type == 'tool':
		batch = []
		for message in reversed(messages):
			if message.type != 'tool':
				break
			if message.id in caps:
				batch.append(message)
		if not batch:
			return []
		messages = list(reversed(batch))
	elif messages[-1].type != 'human':
		return []
	return recall_references({'messages': messages, 'tool_result_caps': caps}, sources, question.content, visible)
