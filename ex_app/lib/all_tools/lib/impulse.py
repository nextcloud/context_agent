# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Impulse radius classification for tools.

Every tool carries an *impulse radius hook*: a callable that receives the same
parameters the tool itself was called with and answers a single question --
**who gains access to the item this call touches?**

	``SELF``        nobody new gains access (reads, edits of the user's own data)
	``INDIVIDUALS`` a bounded, named set of people (a direct share, an invite)
	``GROUP``       a group, team, board or conversation audience
	``EXTERNAL``    anyone outside this Nextcloud (mail, public link, the internet)

Because the hook sees the arguments, one tool can land in different radii
depending on how it is called: ``schedule_event`` without attendees is ``SELF``,
with attendees it is ``INDIVIDUALS``. Hooks may be async and may call the
Nextcloud API, so ``send_message_to_conversation`` can look the conversation up
and answer ``INDIVIDUALS`` for a one-to-one chat but ``EXTERNAL`` for a public
room.

For actions that modify an item which already has an audience (editing a team
wiki page, posting in a conversation) the radius is that existing audience -- the
audience is who the action reaches.

Actions that *withdraw* access (deleting a share, removing a team member) disclose
nothing, but they are :func:`destructive`, and the radius of a destructive call is
read as how far the thing being lost reached. So a withdrawal reports the reach of
the access it takes away: revoking a group share is ``GROUP``, because a group is
what loses something. ``SELF`` is for a call that takes away nothing anybody else
had -- deleting a private note, not evicting a team from a folder.

Radius answers who a call reaches, which says nothing about whether it takes
something away. That is the second dimension: a tool marked :func:`destructive`
deletes or overwrites something, and those are confirmed on their own threshold,
so emptying a folder of your own files can still be worth asking about even
though it discloses nothing. Like the radius, it can depend on the arguments --
:func:`destructive_if` takes a hook, because copying onto a free path destroys
nothing while copying onto a taken one replaces a file.

The third dimension is whether a call can be taken back. :func:`reversibility`
answers it in three steps: ``REVERSIBLE`` when the user (or the agent) can
simply undo it -- unarchive it, remove the label; ``RECOVERABLE`` when it can
only be fished out of a trash bin or a version history, which may expire;
``IRREVERSIBLE`` when it is gone for good. That covers disclosure as much as
deletion: a sent email or a posted message cannot be unsent, and a share cannot
be unseen -- revoking it does not take back what was read. Notifications a call
sets off along the way do not count -- assigning a card notifies the assignee,
but unassigning them takes the assignment back all the same.

The fourth is how many items a call changes, adds, deletes or sends to --
:func:`item_count`. It counts recursively, so deleting a folder counts what is in
it, and emailing forty people counts forty. Hooks are told how far to count
(``count_limit``) and may stop there, since past the admin's bar the exact number
no longer changes the answer. Tools that only read are :func:`read_only`: they
can always be taken back and change nothing.

None of the dimensions says anything about what a call lets the agent do
*later*. A handful of tools hand the agent a lever it can pull unattended
afterwards -- a scheduled task runs on its own, with its own prompt, reaching
wherever its tools reach. Their reach is not knowable at classification time, so
they carry :func:`always_confirm` and are asked about no matter how the
thresholds are set.

Every tool is expected to answer all of these. A tool that does not -- MCP tools
cannot be decorated -- or whose hook fails is assumed to be as bad as it can be:
the widest radius, irreversible, and an unknown number of items. The admin can
vouch for individual MCP tools instead, which marks them :func:`always_allow`,
or trust a server's own tool annotations, which :func:`from_mcp_annotations`
turns into the markers above.

All of them feed a :class:`ConfirmationPolicy`, which compares them against
their admin-configured thresholds and honours :func:`always_confirm`
unconditionally.

None of this tells the user *which* item a call touches. Tools are mostly called
with IDs, so a call the user is asked about can say no more than "card 4711". A
tool can name it with :func:`confirmation_display`, which the confirmation dialog
shows with the action.
"""
import asyncio
import inspect
import unicodedata
from dataclasses import dataclass
from enum import IntEnum


class ImpulseRadius(IntEnum):
	"""Who gains access through a tool call, ordered by how far the call reaches."""

	SELF = 0
	"""Nobody new gains access."""
	INDIVIDUALS = 1
	"""A bounded list of named people gains access."""
	GROUP = 2
	"""A group, team, board or conversation audience gains access."""
	EXTERNAL = 3
	"""Someone outside this Nextcloud instance gains access."""


class Reversibility(IntEnum):
	"""Whether a tool call can be taken back, ordered by how hard that is."""

	REVERSIBLE = 0
	"""The user can undo it directly: unarchive it, remove the label."""
	RECOVERABLE = 1
	"""It can only be restored from a trash bin or a version history."""
	IRREVERSIBLE = 2
	"""It cannot be taken back: a permanent deletion, a sent message."""


# Used when a tool carries no hook at all (MCP tools cannot be decorated) and
# when a hook fails: assume the widest reach so the user is always asked.
DEFAULT_IMPULSE_RADIUS = ImpulseRadius.EXTERNAL

DEFAULT_IMPULSE_THRESHOLD = ImpulseRadius.INDIVIDUALS

IMPULSE_THRESHOLD_SETTING_ID = 'impulse_radius_threshold'

# Deletions are confirmed from this radius on. SELF means every deletion is
# confirmed, since no call reaches less far than that.
DEFAULT_DESTRUCTIVE_THRESHOLD = ImpulseRadius.SELF

DESTRUCTIVE_THRESHOLD_SETTING_ID = 'destructive_radius_threshold'

# Used like DEFAULT_IMPULSE_RADIUS: a call nobody can vouch for cannot be undone.
DEFAULT_REVERSIBILITY = Reversibility.IRREVERSIBLE

# Calls that cannot be taken back are confirmed from this radius on.
DEFAULT_IRREVERSIBLE_THRESHOLD = ImpulseRadius.INDIVIDUALS

IRREVERSIBLE_THRESHOLD_SETTING_ID = 'irreversible_radius_threshold'

# Which calls the irreversible threshold applies to: only those that are gone for
# good, or also those that have to be restored from a trash bin.
DEFAULT_IRREVERSIBLE_FROM = Reversibility.IRREVERSIBLE

IRREVERSIBLE_FROM_SETTING_ID = 'irreversible_from'

# Whether a deletion that can be undone directly skips the deletion threshold.
DEFAULT_RELAX_REVERSIBLE_DELETIONS = False

RELAX_REVERSIBLE_DELETIONS_SETTING_ID = 'relax_reversible_deletions'

# A turn changing more items than this, all its calls together, is confirmed.
DEFAULT_ITEM_COUNT_THRESHOLD = 10

ITEM_COUNT_THRESHOLD_SETTING_ID = 'item_count_threshold'

# MCP tools the admin vouches for, so they are never confirmed: a comma or newline
# separated list of tool names, or '*' for all of them.
MCP_ALWAYS_ALLOW_SETTING_ID = 'mcp_always_allow'

_ATTR = 'impulse_hook'
_DESTRUCTIVE_ATTR = 'impulse_destructive'
_ALWAYS_CONFIRM_ATTR = 'impulse_always_confirm'
_REVERSIBILITY_ATTR = 'impulse_reversibility'
_ITEM_COUNT_ATTR = 'impulse_item_count'
_ALWAYS_ALLOW_ATTR = 'impulse_always_allow'
# The radius passed to impulse() when it is a constant rather than a hook, kept so
# it can be read without calling anything: see static_classification().
_STATIC_RADIUS_ATTR = 'impulse_static_radius'
_LABEL_ATTR = 'impulse_confirmation_display'
_HIGHLIGHT_ATTR = 'impulse_confirmation_highlight'

# The names a confirmation label may go by, shared by every tool so the same
# thing is always called the same: a client shows them as they are, or translates
# them, and a name is never renamed once clients rely on it. The Assistant keeps a
# translated name for each (labelNames in src/components/ChattyLLM/AgencyAction.vue),
# so a name added here wants one there too; until then it shows untranslated.
LABEL_FIELDS = frozenset({
	'board', 'stack', 'card', 'target_stack', 'card_label', 'user',
	'table', 'column', 'row',
	'collective', 'page', 'parent_page', 'target_page',
	'form', 'bookmark', 'folder', 'target_folders', 'recipe',
	'file', 'shared_with', 'public_link', 'team', 'member',
	'sender', 'recipients', 'scheduled_task', 'project', 'assignee',
	'conversation', 'author', 'message', 'poll', 'options',
	'ticket', 'ticket_number',
})

# A label names an item, it is not a place for the text being sent: longer
# values are cut. A field naming several items holds a list of them.
LABEL_MAX_LENGTH = 100
# A label is only worth so much of a wait: past this the call is shown without one.
LABEL_TIMEOUT_SECONDS = 5

# The parameter an item count hook declares to be told how far to count.
COUNT_LIMIT_PARAM = 'count_limit'


def parse_impulse_radius(value, default=DEFAULT_IMPULSE_RADIUS) -> ImpulseRadius:
	"""Turn a setting value ('self', 'group', 2, ...) into an ImpulseRadius."""
	if isinstance(value, ImpulseRadius):
		return value
	if isinstance(value, int):
		try:
			return ImpulseRadius(value)
		except ValueError:
			return default
	if isinstance(value, str):
		try:
			return ImpulseRadius[value.strip().upper()]
		except KeyError:
			return default
	return default


def parse_reversibility(value, default=DEFAULT_REVERSIBILITY) -> Reversibility:
	"""Turn a setting or hook value ('recoverable', 1, ...) into a Reversibility."""
	if isinstance(value, Reversibility):
		return value
	if isinstance(value, int) and not isinstance(value, bool):
		try:
			return Reversibility(value)
		except ValueError:
			return default
	if isinstance(value, str):
		try:
			return Reversibility[value.strip().upper()]
		except KeyError:
			return default
	return default


def impulse(radius_or_hook):
	"""Attach an impulse radius hook to a tool function.

	Pass a constant radius when the reach never depends on the arguments::

		@tool
		@impulse(ImpulseRadius.EXTERNAL)
		async def send_email(...): ...

	or a hook taking (a subset of) the tool's parameters when it does. The hook
	may be sync or async and may hit the Nextcloud API::

		async def _share_radius(share_with_group=False, **kwargs):
			return ImpulseRadius.GROUP if share_with_group else ImpulseRadius.INDIVIDUALS

		@tool
		@impulse(_share_radius)
		async def share(...): ...
	"""
	radius = None
	if callable(radius_or_hook):
		hook = radius_or_hook
	else:
		radius = parse_impulse_radius(radius_or_hook)

		async def hook(**_kwargs):
			return radius

	def decorator(tool_func):
		setattr(tool_func, _ATTR, hook)
		setattr(tool_func, _STATIC_RADIUS_ATTR, radius)
		return tool_func

	return decorator


def destructive(tool_func):
	"""Mark a tool as destroying content the user had.

	Applied to the tool function like :func:`impulse`, and independent of it: a
	deletion can reach anyone at all, from a note only the user can see to a page
	in a team wiki.

		@tool
		@impulse(ImpulseRadius.SELF)
		@destructive
		async def delete_memory(path: str): ...

	Deleting is the obvious case, but overwriting is the same loss by another
	name: writing a file that already exists leaves the user just as short of what
	was there before. Use :func:`destructive_if` when only some arguments do that.
	"""
	setattr(tool_func, _DESTRUCTIVE_ATTR, True)
	return tool_func


def destructive_if(hook):
	"""Mark a tool as destroying something only for certain arguments.

	Some tools overwrite or create depending on what is already there: copying
	onto a free path costs nothing, copying onto a taken one replaces a file. The
	hook takes (a subset of) the tool's parameters, exactly like an impulse hook,
	and answers whether *this* call destroys something::

		async def _overwrites(destination_path=None):
			return await file_exists(nc, destination_path)

		@tool
		@impulse(transfer_radius)
		@destructive_if(_overwrites)
		async def copy_file(...): ...

	A hook that raises is read as destroying something, so a question that cannot
	be answered still reaches the user.
	"""
	def decorator(tool_func):
		setattr(tool_func, _DESTRUCTIVE_ATTR, hook)
		return tool_func

	return decorator


async def classify_destructive(tool, tool_args: dict, *, failed: set[str] | None = None) -> bool:
	"""Whether this call deletes or overwrites something.

	A hook that fails adds 'destructive' to ``failed``.
	"""
	tool_action = _tool_action(tool)
	if tool_action is None:
		return False
	marker = getattr(tool_action, _DESTRUCTIVE_ATTR, False)
	if not callable(marker):
		return bool(marker)
	try:
		return bool(await _run_hook(marker, tool_args))
	except Exception as e:  # noqa: BLE001 - a hook must never break a tool call
		print(f"Destructiveness hook for '{getattr(tool, 'name', tool)}' failed ({e!r}), assuming it destroys something")
		if failed is not None:
			failed.add('destructive')
		return True


def reversibility(level_or_hook):
	"""Attach how far a tool call can be taken back.

	A constant when it never depends on the arguments::

		@tool
		@impulse(ImpulseRadius.EXTERNAL)
		@reversibility(Reversibility.IRREVERSIBLE)
		async def send_email(...): ...

	or a hook taking (a subset of) the tool's parameters, like an impulse hook,
	when it does -- creating a file on a free path can be undone by deleting it,
	writing over a taken one can only be undone from its versions::

		async def _write_reversibility(path=None):
			return Reversibility.RECOVERABLE if await file_exists(nc, path) else Reversibility.REVERSIBLE

	A hook that raises is read as :attr:`Reversibility.IRREVERSIBLE`.
	"""
	if callable(level_or_hook):
		marker = level_or_hook
	else:
		marker = parse_reversibility(level_or_hook)

	def decorator(tool_func):
		setattr(tool_func, _REVERSIBILITY_ATTR, marker)
		return tool_func

	return decorator


def item_count(count_or_hook):
	"""Attach how many items a tool call changes, adds, deletes or sends to.

	A constant for the common case of a tool that touches a single item::

		@tool
		@impulse(path_radius)
		@reversibility(Reversibility.REVERSIBLE)
		@item_count(1)
		async def create_folder(path: str): ...

	or a hook taking (a subset of) the tool's parameters when it depends on them.
	Count recursively: deleting a folder deletes everything in it. A hook may
	declare ``count_limit`` to be told how far counting is worth it -- past that
	the call is confirmed anyway, so it can stop walking a large tree there::

		async def _tree_size(path=None, count_limit=None):
			return await count_nodes(nc, path, stop_at=count_limit)

	A hook that raises is read as an unknown count, which is always confirmed.
	"""
	marker = count_or_hook if callable(count_or_hook) else int(count_or_hook)

	def decorator(tool_func):
		setattr(tool_func, _ITEM_COUNT_ATTR, marker)
		return tool_func

	return decorator


def read_only(tool_func):
	"""Mark a tool as only reading: there is nothing to take back, nothing changes.

	Shorthand for ``@reversibility(Reversibility.REVERSIBLE)`` and
	``@item_count(0)``. The radius still needs its own :func:`impulse` -- reading
	something to the model is not the same as reading it out to a group.
	"""
	setattr(tool_func, _REVERSIBILITY_ATTR, Reversibility.REVERSIBLE)
	setattr(tool_func, _ITEM_COUNT_ATTR, 0)
	return tool_func


def always_allow(tool_func):
	"""Mark a tool as never needing confirmation whatever the thresholds are set to.

	Not for built-in tools, which say honestly what they do. This is for tools
	nobody can classify -- MCP tools -- that the admin has vouched for. Their calls
	are not classified at all, add nothing to a batch's item count, and are left
	out of every gate, even an impulse threshold that confirms everything.
	"""
	setattr(tool_func, _ALWAYS_ALLOW_ATTR, True)
	return tool_func


def from_mcp_annotations(tool_func, annotations: dict | None):
	"""Mark an MCP tool by the annotations its server declares for it.

	Only for servers the admin trusts: annotations are hints the server makes up,
	and a server that lies about them would get its calls waved through. Hints
	that are missing take the spec's defaults, which assume the worst:

	- ``readOnlyHint`` reads nothing out to anyone new, like any built-in
	  :func:`read_only` tool: ``SELF``, nothing destroyed, nothing to count
	- ``destructiveHint`` (default true) marks it :func:`destructive`
	- ``openWorldHint`` (default true) reaches ``EXTERNAL``; a closed world
	  still has an audience nobody can name, so it is ``GROUP``

	A tool that is neither read-only nor known to stay in a closed world and leave
	things alone is ``IRREVERSIBLE``: a sent message is not destructive either.
	The hints say nothing about how many items a call touches, so a tool that
	writes keeps an unknown count, and is still confirmed.
	"""
	annotations = annotations or {}
	if annotations.get('readOnlyHint') is True:
		return read_only(impulse(ImpulseRadius.SELF)(tool_func))
	destroys = annotations.get('destructiveHint') is not False
	open_world = annotations.get('openWorldHint') is not False
	impulse(ImpulseRadius.EXTERNAL if open_world else ImpulseRadius.GROUP)(tool_func)
	if destroys:
		destructive(tool_func)
	if destroys or open_world:
		return reversibility(Reversibility.IRREVERSIBLE)(tool_func)
	return reversibility(Reversibility.RECOVERABLE)(tool_func)


def is_always_allowed(tool) -> bool:
	"""Whether this tool is never confirmed, whatever its classification."""
	tool_action = _tool_action(tool)
	if tool_action is None:
		return False
	return bool(getattr(tool_action, _ALWAYS_ALLOW_ATTR, False))


def _tool_action(tool):
	return getattr(tool, 'coroutine', None) or getattr(tool, 'func', None)


async def _run_hook(hook, tool_args: dict, extra: dict | None = None):
	kwargs = _select_hook_kwargs(hook, tool_args or {})
	if extra:
		kwargs.update(_select_hook_kwargs(hook, extra))
	result = hook(**kwargs)
	if inspect.isawaitable(result):
		result = await result
	return result


async def classify_reversibility(tool, tool_args: dict, *, failed: set[str] | None = None) -> Reversibility:
	"""How far this call can be taken back. A hook that fails adds 'reversibility' to ``failed``."""
	tool_action = _tool_action(tool)
	marker = getattr(tool_action, _REVERSIBILITY_ATTR, None) if tool_action is not None else None
	if marker is None:
		print(f"No reversibility on tool '{getattr(tool, 'name', tool)}', assuming {DEFAULT_REVERSIBILITY.name}")
		return DEFAULT_REVERSIBILITY
	if not callable(marker):
		return marker
	try:
		return parse_reversibility(await _run_hook(marker, tool_args))
	except Exception as e:  # noqa: BLE001 - a hook must never break a tool call
		print(f"Reversibility hook for '{getattr(tool, 'name', tool)}' failed ({e!r}), assuming {DEFAULT_REVERSIBILITY.name}")
		if failed is not None:
			failed.add('reversibility')
		return DEFAULT_REVERSIBILITY


async def classify_item_count(tool, tool_args: dict, count_limit: int, *, failed: set[str] | None = None) -> int | None:
	"""How many items this call touches, no higher than ``count_limit``, or None
	when nobody can say. A hook that fails adds 'item_count' to ``failed``.
	"""
	tool_action = _tool_action(tool)
	marker = getattr(tool_action, _ITEM_COUNT_ATTR, None) if tool_action is not None else None
	if marker is None:
		print(f"No item count on tool '{getattr(tool, 'name', tool)}', assuming it is unknown")
		return None
	try:
		count = await _run_hook(marker, tool_args, {COUNT_LIMIT_PARAM: count_limit}) if callable(marker) else marker
		if count is None:
			return None
		return min(max(int(count), 0), count_limit)
	except Exception as e:  # noqa: BLE001 - a hook must never break a tool call
		print(f"Item count hook for '{getattr(tool, 'name', tool)}' failed ({e!r}), assuming it is unknown")
		if failed is not None:
			failed.add('item_count')
		return None


def always_confirm(tool_func):
	"""Mark a tool as needing confirmation whatever the thresholds are set to.

	For the few tools whose reach is not the reach of this call: scheduling a task
	discloses nothing now, but hands the agent a prompt it will run unattended
	later, with whatever radius the tools it then picks happen to have. There is
	no radius that describes that honestly, so these opt out of the comparison
	instead of being given an inflated one.

		@tool
		@impulse(ImpulseRadius.SELF)
		@always_confirm
		async def create_scheduled_task(...): ...
	"""
	setattr(tool_func, _ALWAYS_CONFIRM_ATTR, True)
	return tool_func


def is_always_confirmed(tool) -> bool:
	"""Whether this tool is confirmed regardless of its radius."""
	tool_action = _tool_action(tool)
	if tool_action is None:
		return False
	return bool(getattr(tool_action, _ALWAYS_CONFIRM_ATTR, False))


def confirmation_display(*, labels=None, highlight=()):
	"""Attach what the user is shown of a call they confirm: the items it touches
	(``labels``) and what it sends or sets (``highlight``).

	Without it the confirmation dialog falls back to the tool name and the first
	few arguments, which for most tools are IDs. ``labels`` is a hook that takes (a
	subset of) the tool's parameters, like an impulse hook, and returns the items by
	name, under the names in :data:`LABEL_FIELDS`, most specific first; a field
	naming several items, like the recipients of a mail, takes a list. It may be
	async and may look the items up::

		async def _card_labels(board_id, card_id):
			card = await get_card(nc, board_id, card_id)
			return {'card': card.title, 'board': card.board_title}

		@tool
		@impulse(ImpulseRadius.GROUP)
		@confirmation_display(labels=_card_labels)
		async def move_card(board_id: int, card_id: int, stack_id: int): ...

	Build the label from what the call will actually act on: look the item up by
	the ID the tool uses, never echo arguments that only describe it. The model
	writes the arguments, and the labels are what the user reads to know what they
	confirm -- a tool taking ``ticket_id`` and a ``ticket_title`` for show would let
	a model that was talked into it present a note on one ticket as a note on
	another. The arguments stay visible in the details, but the labels are what is
	read.

	It only runs for calls the user is asked about. A hook that raises, returns
	nothing or takes longer than :data:`LABEL_TIMEOUT_SECONDS` leaves the call
	without labels, so the dialog shows it as before -- unlike the classification
	hooks, a missing label hides nothing worth asking. A name not in
	:data:`LABEL_FIELDS` is left out, and the others are kept.

	``highlight`` names the arguments that are what the call sends or sets -- the
	subject and body of a mail, the new title of a card -- so the user reads them
	next to the labels rather than among the ids. They are shown as the call has
	them, so unlike the labels they need no lookup, and a tool with nothing to look
	up can highlight alone::

		@confirmation_display(labels=_mail_labels, highlight=('subject', 'body'))
		async def send_email(subject: str, body: str, account_id: int): ...

		@confirmation_display(highlight=('title',))
		async def create_board(title: str): ...

	The Assistant translates the names of highlighted arguments (highlightNames in
	src/components/ChattyLLM/AgencyAction.vue), so renaming a highlighted
	parameter, or highlighting a new name, wants a change there too; until then
	the name shows untranslated.
	"""
	highlight = tuple(highlight)

	def decorator(tool_func):
		parameters = inspect.signature(tool_func).parameters
		unknown = [name for name in highlight if name not in parameters]
		if unknown:
			# A misspelled name would quietly highlight nothing.
			raise ValueError(f'{tool_func.__name__} has no parameters {unknown} to highlight')
		setattr(tool_func, _LABEL_ATTR, labels)
		setattr(tool_func, _HIGHLIGHT_ATTR, highlight)
		return tool_func

	return decorator


def highlighted_arguments(tool, tool_args: dict) -> list[str]:
	"""The arguments of this call its tool highlights, in the tool's order, left
	out when the call does not set them."""
	tool_action = _tool_action(tool)
	highlight = getattr(tool_action, _HIGHLIGHT_ATTR, ()) if tool_action is not None else ()
	return [name for name in highlight if (tool_args or {}).get(name) not in (None, '', [])]


async def describe_tool_call(tool, tool_args: dict) -> dict[str, str | list[str]] | None:
	"""The labels a call is confirmed under, or None when its tool gives none."""
	tool_action = _tool_action(tool)
	hook = getattr(tool_action, _LABEL_ATTR, None) if tool_action is not None else None
	if hook is None:
		return None
	try:
		label = await asyncio.wait_for(_run_hook(hook, tool_args), LABEL_TIMEOUT_SECONDS)
	except asyncio.TimeoutError:
		print(f"Confirmation label hook for '{getattr(tool, 'name', tool)}' took over {LABEL_TIMEOUT_SECONDS}s, showing it without a label")
		return None
	except Exception as e:  # noqa: BLE001 - a hook must never break a tool call
		# Only the type: hooks raise with the names of what they looked up, which do not belong in the log.
		print(f"Confirmation label hook for '{getattr(tool, 'name', tool)}' failed ({type(e).__name__}), showing it without a label")
		return None
	if label is None:
		return None
	if not isinstance(label, dict):
		# Only the type: the value names items, and item names do not belong in the log.
		print(f"Confirmation label hook for '{getattr(tool, 'name', tool)}' returned a {type(label).__name__} rather than a map of labels; showing it without a label")
		return None
	unknown = sorted(str(name) for name in label if name not in LABEL_FIELDS)
	if unknown:
		# A name nobody agreed on would be shown to nobody's standard; the tests catch it.
		print(f"Confirmation label hook for '{getattr(tool, 'name', tool)}' used {unknown}, which are not in LABEL_FIELDS; leaving them out")
	labels = {}
	for name, value in label.items():
		if name not in LABEL_FIELDS:
			continue
		value = [clean_label(item) for item in value] if isinstance(value, (list, tuple)) else clean_label(value)
		value = [item for item in value if item] if isinstance(value, list) else value
		if value:
			labels[name] = value
	return labels or None


def clean_label(value) -> str:
	"""One line of visible text, no longer than :data:`LABEL_MAX_LENGTH`."""
	if value is None:
		return ''
	value = ' '.join(_strip_invisible(str(value)).split())
	if len(value) > LABEL_MAX_LENGTH:
		value = value[:LABEL_MAX_LENGTH - 1].rstrip() + '…'
	return value


def _strip_invisible(text: str) -> str:
	"""Drop what would make a label read other than it is.

	Labels carry titles other people chose -- a Zammad ticket is titled by whoever
	mailed in. Bidirectional overrides (U+202E) would reorder what the user reads,
	and zero-width characters can hide text in plain sight, so format characters
	go; control characters become spaces, like the line breaks among them.
	"""
	return ''.join(
		' ' if unicodedata.category(ch) == 'Cc' else ch
		for ch in text
		if unicodedata.category(ch) != 'Cf'
	)


def get_impulse_hook(tool):
	"""Return the impulse hook of a LangChain tool, or None if it carries none."""
	tool_action = _tool_action(tool)
	if tool_action is None:
		return None
	return getattr(tool_action, _ATTR, None)


def _select_hook_kwargs(hook, tool_args: dict) -> dict:
	"""Pass only what the hook declares, unless it takes **kwargs.

	Tool arguments come from a model, so they can be incomplete or carry keys the
	hook never asked about. Filtering here keeps hooks free of defensive noise.
	Shared by all hooks: impulse radius, :func:`destructive_if`,
	:func:`reversibility`, :func:`item_count` and :func:`confirmation_display`.
	"""
	try:
		parameters = inspect.signature(hook).parameters
	except (TypeError, ValueError):
		return dict(tool_args)
	if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
		return dict(tool_args)
	accepted = {
		name for name, p in parameters.items()
		if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
	}
	return {k: v for k, v in tool_args.items() if k in accepted}


async def classify_tool_call(tool, tool_args: dict, *, failed: set[str] | None = None) -> ImpulseRadius:
	"""Run a tool's impulse hook over the arguments it is about to be called with.

	A hook that fails adds 'impulse_radius' to ``failed``. A tool without a hook is
	not a failure: nobody declared its reach, but nothing went wrong finding it out.
	"""
	hook = get_impulse_hook(tool)
	if hook is None:
		print(f"No impulse hook on tool '{getattr(tool, 'name', tool)}', assuming {DEFAULT_IMPULSE_RADIUS.name}")
		return DEFAULT_IMPULSE_RADIUS
	try:
		return parse_impulse_radius(await _run_hook(hook, tool_args))
	except Exception as e:  # noqa: BLE001 - a hook must never break a tool call
		print(f"Impulse hook for '{getattr(tool, 'name', tool)}' failed ({e!r}), assuming {DEFAULT_IMPULSE_RADIUS.name}")
		if failed is not None:
			failed.add('impulse_radius')
		return DEFAULT_IMPULSE_RADIUS


@dataclass(frozen=True)
class StaticClassification:
	"""What can be said about a tool before it is called, without running a hook.

	A field is None when the answer depends on the arguments. A tool that carries
	no marker at all -- an MCP tool, which cannot be decorated -- is described by
	the worst case, so a client is never told it is harmless because nobody said.
	"""

	radius: ImpulseRadius | None
	destroys: bool | None
	reversibility: Reversibility | None
	item_count: int | None
	always: bool = False
	allowed: bool = False

	@property
	def read_only(self) -> bool:
		"""Whether every call only reads: nothing to take back, nothing changes, and
		nothing that insists on being confirmed anyway.
		"""
		return (
			self.destroys is False and self.reversibility == Reversibility.REVERSIBLE
			and self.item_count == 0 and not self.always
		)


def static_classification(tool) -> StaticClassification:
	"""Describe a tool from its markers alone, for clients that have to decide
	before there are any arguments -- the hints the MCP server hands out.
	"""
	tool_action = _tool_action(tool)
	unmarked = getattr(tool_action, _ATTR, None) is None
	if unmarked:
		radius = DEFAULT_IMPULSE_RADIUS
	else:
		radius = getattr(tool_action, _STATIC_RADIUS_ATTR, None)
	# The hooks read a missing destructive marker as False, which is safe there
	# since the reversibility and count defaults still confirm the call. A client
	# only reading destructiveHint has no such backstop.
	destroys = getattr(tool_action, _DESTRUCTIVE_ATTR, unmarked)
	reversibility_marker = getattr(tool_action, _REVERSIBILITY_ATTR, DEFAULT_REVERSIBILITY)
	count = getattr(tool_action, _ITEM_COUNT_ATTR, None)
	return StaticClassification(
		radius=radius,
		destroys=None if callable(destroys) else bool(destroys),
		reversibility=None if callable(reversibility_marker) else reversibility_marker,
		item_count=None if callable(count) else count,
		always=is_always_confirmed(tool),
		allowed=is_always_allowed(tool),
	)


@dataclass(frozen=True)
class CallClassification:
	"""Everything the hooks answered about one tool call."""

	radius: ImpulseRadius
	destroys: bool
	reversibility: Reversibility
	item_count: int | None
	"""How many items it touches, capped at the policy's count limit; None if unknown."""
	always: bool = False
	allowed: bool = False
	"""Vouched for by the admin with :func:`always_allow`: no gate looks at it."""
	unchecked: frozenset[str] = frozenset()
	"""The dimensions whose hook failed, e.g. because the server was busy, and that
	hold the worst case instead of an answer: 'impulse_radius', 'destructive',
	'reversibility' or 'item_count'."""


# What an always allowed call is recorded as; its hooks are never run.
ALLOWED_CALL = CallClassification(ImpulseRadius.SELF, False, Reversibility.REVERSIBLE, 0, allowed=True)


async def classify_call(tool, tool_args: dict, count_limit: int) -> CallClassification:
	"""Everything the hooks of a tool say about one call of it.

	The hooks may hit the network, so run them against each other rather than one
	after the other.
	"""
	if is_always_allowed(tool):
		return ALLOWED_CALL
	failed: set[str] = set()
	radius, destroys, reversibility, item_count = await asyncio.gather(
		classify_tool_call(tool, tool_args, failed=failed),
		classify_destructive(tool, tool_args, failed=failed),
		classify_reversibility(tool, tool_args, failed=failed),
		classify_item_count(tool, tool_args, count_limit, failed=failed),
	)
	return CallClassification(
		radius, destroys, reversibility, item_count, is_always_confirmed(tool), unchecked=frozenset(failed),
	)


@dataclass(frozen=True)
class ConfirmationPolicy:
	"""The admin's thresholds, and what they make of a batch of tool calls.

	Each threshold is a gate of its own, and a batch is confirmed as soon as one of
	them is reached by one of its calls:

	- any call reaching the impulse threshold
	- a deletion or overwrite reaching the deletion threshold -- unless it can be
	  undone directly and the admin chose to let those through
	- a call that cannot be taken back reaching the irreversible threshold; what
	  counts as "cannot be taken back" is :attr:`irreversible_from`
	- more items than :attr:`item_count_threshold`, all calls of the batch together,
	  since the user confirms them together
	- a call marked :func:`always_confirm`

	Calls the admin marked :func:`always_allow` are left out before any of this.
	"""

	impulse_threshold: ImpulseRadius = DEFAULT_IMPULSE_THRESHOLD
	destructive_threshold: ImpulseRadius = DEFAULT_DESTRUCTIVE_THRESHOLD
	irreversible_threshold: ImpulseRadius = DEFAULT_IRREVERSIBLE_THRESHOLD
	irreversible_from: Reversibility = DEFAULT_IRREVERSIBLE_FROM
	relax_reversible_deletions: bool = DEFAULT_RELAX_REVERSIBLE_DELETIONS
	item_count_threshold: int = DEFAULT_ITEM_COUNT_THRESHOLD

	@property
	def count_limit(self) -> int:
		"""How far a single call needs counting: one past the bar settles it."""
		return self.item_count_threshold + 1

	def _destroys(self, call: CallClassification) -> bool:
		if not call.destroys:
			return False
		return not (self.relax_reversible_deletions and call.reversibility == Reversibility.REVERSIBLE)

	def reasons(self, calls: list[CallClassification]) -> list[str]:
		"""Why this batch has to be confirmed, one line per gate it reaches; empty
		when it can run right away.
		"""
		reasons = []
		calls = [call for call in calls if not call.allowed]
		if any(call.always for call in calls):
			reasons.append('a call is always confirmed')
		radius = max((call.radius for call in calls), default=None)
		if radius is not None and radius >= self.impulse_threshold:
			reasons.append(f'impulse radius {radius.name} reaches {self.impulse_threshold.name}')
		radius = max((call.radius for call in calls if self._destroys(call)), default=None)
		if radius is not None and radius >= self.destructive_threshold:
			reasons.append(f'a deletion reaching {radius.name} reaches {self.destructive_threshold.name}')
		radius = max((call.radius for call in calls if call.reversibility >= self.irreversible_from), default=None)
		if radius is not None and radius >= self.irreversible_threshold:
			reasons.append(f'an irreversible call reaching {radius.name} reaches {self.irreversible_threshold.name}')
		counts = [call.item_count for call in calls]
		if any(count is None for count in counts):
			reasons.append('a call touches an unknown number of items')
		elif sum(counts) > self.item_count_threshold:
			reasons.append(f'{sum(counts)} items exceed {self.item_count_threshold}')
		return reasons

	def needs_confirmation(self, calls: list[CallClassification]) -> bool:
		"""Whether this batch of calls must be confirmed by the user."""
		return bool(self.reasons(calls))
