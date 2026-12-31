# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import re
from datetime import datetime
from typing import Literal, Optional

import pytz
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp, NextcloudException
from nc_py_api.talk import (
	AttendeePermissions,
	Conversation,
	ConversationType,
	ParticipantType,
	TalkMessage,
	WebinarLobbyStates,
)

from ex_app.lib.all_tools.lib.files import count_shared_tree
from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	destructive,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.session import nc_request
from ex_app.lib.all_tools.lib.tz import profile_timezone, since_timestamp, user_timezone_async

TYPE_NAMES = {
	ConversationType.ONE_TO_ONE: 'one-to-one',
	ConversationType.GROUP: 'group',
	ConversationType.PUBLIC: 'public',
	ConversationType.CHANGELOG: 'changelog',
	ConversationType.FORMER: 'former one-to-one',
	ConversationType.NOTE_TO_SELF: 'note-to-self',
}

# Talk names mention parameters after the mention: mention-group1, mention-team1. The parameter type is not
# reliable for teams: Talk falls back to 'highlight' when the Teams app cannot resolve the team.
# Whether a group or team includes the user would cost a membership request per message.
GROUP_MENTION_PREFIXES = ('mention-group', 'mention-team')
# Only things other tools act on. People, groups, rooms and 'highlight' (deleted users, phone callers,
# thread titles) are named in the text already.
OBJECT_TYPES = ('file', 'talk-poll', 'deck-card', 'geo-location')
PLACEHOLDER = re.compile(r'\{([^{}]+)\}')
# Talk returns at most 200 messages per history request
TALK_PAGE_SIZE = 200
# Talk can't seek to a date, so a before far back means paging through everything newer
MAX_HISTORY_PAGES = 25


# Talk's participantType, named the way the moderation UI names them
PARTICIPANT_ROLES = {
	1: 'owner',
	2: 'moderator',
	3: 'user',
	4: 'guest',
	5: 'user joined by public link',
	6: 'guest moderator',
}


def participant_summary(participant: dict) -> dict:
	"""The fields of a Talk participant the model acts on; Talk sends some thirty."""
	summary = {
		# A guest invited by email has no name until they set one; Talk gives moderators the address they were invited with
		'name': participant.get('displayName') or participant.get('invitedActorId') or '',
		# users, groups, circles, guests, emails, federated_users, phones, bots
		'actor_type': participant.get('actorType'),
		'actor_id': participant.get('actorId'),
		'role': PARTICIPANT_ROLES.get(participant.get('participantType'), 'unknown'),
		# inCall is a bit field of call flags; 0 means not in the call
		'in_call': bool(participant.get('inCall')),
	}
	if participant.get('status'):
		summary['status'] = participant['status']
	if participant.get('statusMessage'):
		summary['status_message'] = participant['statusMessage']
	return summary


def participant_order(summary: dict) -> tuple[bool, bool]:
	"""In the call first, then online, then everyone else.

	A long list is shortened in its middle before the model sees it, so in a large conversation
	the participants the user most likely asks about must come first to survive that.
	"""
	return not summary['in_call'], summary.get('status') != 'online'


def type_name(conversation_type: ConversationType) -> str:
	# nc_py_api rejects unknown room types when reading conversation_type; the test checks every member is named.
	return TYPE_NAMES[conversation_type]


def _parameters(message_parameters) -> dict:
	# Talk sends an empty JSON list instead of an object when a message has no parameters.
	return message_parameters if isinstance(message_parameters, dict) else {}


def resolve_mentions(message: str, message_parameters) -> str:
	"""Replace each {placeholder} with what the user sees: @name for mentions, the name for files and other objects."""
	params = _parameters(message_parameters)

	# One pass, so a name that contains a placeholder (a file called "{mention-user1}.pdf") is not replaced again.
	def substitute(match):
		key = match.group(1)
		param = params.get(key)
		if param is None:
			return match.group(0)
		if key.startswith('mention-'):
			return '@all' if param.get('type') == 'call' else f"@{param.get('name', param.get('id', ''))}"
		return param.get('name', key)

	return PLACEHOLDER.sub(substitute, message)


def mentions_user(message_parameters, user_id: str):
	"""True if the message mentions the user or @all, 'group' if it mentions a group or team, else False."""
	group = False
	for key, param in _parameters(message_parameters).items():
		if not key.startswith('mention-'):
			continue
		kind = param.get('type')
		# A federated user may share the local id; 'server' marks them as someone else.
		if kind == 'call' or (kind == 'user' and param.get('id') == user_id and not param.get('server')):
			return True
		if key.startswith(GROUP_MENTION_PREFIXES):
			group = True
	return 'group' if group else False


def shared_objects(message_parameters) -> list:
	"""Files, polls, deck cards and other objects in a message, with the ids other tools need."""
	return [
		{'type': param.get('type'), 'id': param.get('id'), 'name': param.get('name')}
		for key, param in _parameters(message_parameters).items()
		if not key.startswith('mention-') and param.get('type') in OBJECT_TYPES
	]


def is_user(actor_type, actor_id, user_id: str) -> bool:
	return actor_type == 'users' and actor_id == user_id


def message_text(message: dict) -> str | None:
	"""The text as the user sees it, or None for a deleted message.

	Talk keeps a deleted message under its author, with deleted: true and a notice like
	"Message deleted by author" as its text, which is not something anyone wrote.
	"""
	if message.get('deleted'):
		return None
	return resolve_mentions(message.get('message', ''), message.get('messageParameters'))


def thread_summary(info: dict, user_id: str, tz) -> dict:
	"""One entry of Talk's recent threads: the thread, who started it with what, and the latest reply."""
	thread = info.get('thread') or {}
	first = info.get('first') or {}
	last = info.get('last') or {}
	summary = {
		'thread_id': thread.get('id'),
		'title': thread.get('title'),
		'replies': thread.get('numReplies', 0),
		'last_activity': datetime.fromtimestamp(thread.get('lastActivity', 0), tz).isoformat(timespec='minutes'),
		# Talk sends no first message once it has expired; a deleted one keeps its author
		'started_by': first.get('actorDisplayName'),
		'started_by_you': is_user(first.get('actorType'), first.get('actorId'), user_id),
		'first_message': message_text(first) if first else None,
	}
	# Without replies Talk gives the first message as the last one too, or nothing
	if summary['replies'] and last and last.get('id') != thread.get('id'):
		summary['last_reply'] = {
			'actor': last.get('actorDisplayName'),
			'by_you': is_user(last.get('actorType'), last.get('actorId'), user_id),
			'message': message_text(last),
			'sent_at': datetime.fromtimestamp(last.get('timestamp', 0), tz).isoformat(timespec='minutes'),
		}
		if last.get('deleted'):
			summary['last_reply']['deleted'] = True
	return summary


def message_entry(m: TalkMessage, user_id: str, tz) -> dict:
	"""A message as the tools return it: who wrote it when, whom it addresses and what it shares."""
	parent = m.parent if isinstance(m.parent, dict) else {}
	entry = {
		'id': m.message_id,
		'timestamp': m.timestamp,
		'sent_at': datetime.fromtimestamp(m.timestamp, tz).isoformat(),
		'actor': m.actor_display_name,
		'actor_id': m.actor_id,
		'by_you': is_user(m.actor_type, m.actor_id, user_id),
		'message': resolve_mentions(m.message, m.message_parameters),
		'mentions_you': mentions_user(m.message_parameters, user_id),
		'reply_to': parent.get('actorDisplayName'),
		'reply_to_you': is_user(parent.get('actorType'), parent.get('actorId'), user_id),
		'is_replyable': m.is_replyable,
		'reactions': m.reactions,
	}
	objects = shared_objects(m.message_parameters)
	if objects:
		entry['objects'] = objects
	return entry


def thread_message_entry(message: dict, thread_id: int, user_id: str, tz) -> dict:
	"""A message of a thread. Unlike in the main chat, its parent does not always mean a reply."""
	entry = message_entry(TalkMessage(message), user_id, tz)
	if (message.get('parent') or {}).get('id') == thread_id:
		# Talk makes the first message the parent of everything posted to the thread without quoting a message
		entry['reply_to'] = None
		entry['reply_to_you'] = False
	if message.get('deleted'):
		entry['message'] = None
		entry['deleted'] = True
	return entry


async def _history_page(nc, token: str, last_known: int | None, thread_id: int | None = None) -> tuple[list, int | None]:
	"""
	Up to a page of messages older than last_known (the newest without it), newest first,
	and the id to continue from, or None at the start of the conversation. With thread_id only messages of that thread.
	"""
	# noStatusUpdate: reading as the agent must not set the user's status to online
	params = {'lookIntoFuture': 0, 'limit': TALK_PAGE_SIZE, 'noStatusUpdate': 1}
	if last_known is not None:
		params['lastKnownMessageId'] = last_known
	if thread_id is not None:
		params['threadId'] = thread_id
	response = await nc_request(
		nc, 'GET', f"{nc.app_cfg.endpoint}/ocs/v2.php/apps/spreed/api/v1/chat/{token}",
		params=params, headers={'OCS-APIRequest': 'true', 'Accept': 'application/json'},
	)
	if response.status_code == 304:
		return [], None
	if response.status_code >= 400:
		raise ValueError(f"Talk could not list the messages (HTTP {response.status_code})")
	# The oldest message Talk looked at, also when it hid all of them (expired, invisible to the user)
	last_given = response.headers.get('X-Chat-Last-Given')
	return response.json()['ocs']['data'], int(last_given) if last_given else None


async def _messages_between(
	nc, token: str, since: int | None, before: int | None, before_id: int | None, n_messages: int,
	thread_id: int | None = None,
) -> tuple[list, int | None]:
	"""
	At most n_messages of the messages with since < timestamp < before and an id below before_id,
	newest first, and the before_id to continue from if more may match, else None.
	With thread_id only the replies in that thread, without its first message and system messages.
	"""
	messages = []
	last_known = before_id
	for _ in range(MAX_HISTORY_PAGES):
		page, last_known = await _history_page(nc, token, last_known, thread_id)
		reached_since = False
		for message in page:
			if thread_id is not None and (message['id'] == thread_id or message.get('systemMessage')):
				continue
			if since is not None and message['timestamp'] <= since:
				# Talk orders by id, not by time, so the rest of the page is still checked
				reached_since = True
			elif before is None or message['timestamp'] < before:
				if len(messages) == n_messages:
					return messages, messages[-1]['id']
				messages.append(message)
		if reached_since or last_known is None:
			return messages, None
	return messages, last_known


# Variation selectors and the zero-width joiner, which a model often drops or adds when it repeats an emoji
_INVISIBLE_IN_NAMES = str.maketrans('', '', '\ufe0e\ufe0f\u200d')


def find_conversation(conversations: list[Conversation], name: str) -> Conversation:
	"""The conversation with the given token or name, ignoring how emoji in the name are encoded."""
	wanted = name.translate(_INVISIBLE_IN_NAMES)
	for conversation in conversations:
		if conversation.token == name or conversation.display_name.translate(_INVISIBLE_IN_NAMES) == wanted:
			return conversation
	raise ValueError(f'No conversation named "{name}". Call list_talk_conversations and pass the exact name or the token.')


MODERATORS = (ParticipantType.OWNER, ParticipantType.MODERATOR, ParticipantType.GUEST_MODERATOR)


def waits_in_lobby(conversation: Conversation) -> bool:
	"""Whether the lobby keeps the user out of the conversation; Talk then reports no messages and none unread."""
	return (
		conversation.lobby_state == WebinarLobbyStates.NON_MODERATORS
		and conversation.participant_type not in MODERATORS
		and not conversation.permissions & AttendeePermissions.IGNORE
	)


async def get_tools(nc: AsyncNextcloudApp):

	async def conversation_radius(conversation_name=None):
		"""How far a conversation reaches: only the user, one person, its participants, or anyone with the link."""
		if conversation_name is None:
			return ImpulseRadius.EXTERNAL
		try:
			conversation = await _get_conversation(conversation_name)
		except ValueError:
			# The name does not resolve; the tool will fail on it, until then assume the worst.
			return ImpulseRadius.EXTERNAL
		if conversation.conversation_type == ConversationType.PUBLIC:
			# Anyone holding the link can read along, including guests without an account.
			return ImpulseRadius.EXTERNAL
		if conversation.conversation_type == ConversationType.NOTE_TO_SELF:
			# The user is its only participant, nobody else reads along.
			return ImpulseRadius.SELF
		if conversation.conversation_type in (ConversationType.ONE_TO_ONE, ConversationType.FORMER):
			return ImpulseRadius.INDIVIDUALS
		return ImpulseRadius.GROUP

	async def _get_conversation(conversation_name: str) -> Conversation:
		return find_conversation(await nc.talk.get_user_conversations(), conversation_name)

	async def _get_token(conversation_name: str) -> str:
		return (await _get_conversation(conversation_name)).token

	async def _get_poll(token: str, poll_id: int) -> dict:
		return await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/poll/{token}/{poll_id}')

	async def conversation_label(conversation_name):
		"""Name the conversation as Talk holds it, also when the model passed its token."""
		return {'conversation': (await _get_conversation(conversation_name)).display_name}

	async def shared_file_label(conversation_name, file_path):
		return {'file': file_path, **await conversation_label(conversation_name)}

	async def message_label(conversation_name, message_id):
		"""Name the message by what Talk holds under this id, not by what the model says it is."""
		conversation = await _get_conversation(conversation_name)
		# Talk has no endpoint for one message alone; its context with limit 0 is just that message.
		context = await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/chat/{conversation.token}/{message_id}/context', params={'limit': 0})
		message = next((m for m in context if m.get('id') == int(message_id)), None)
		if message is None:
			raise ValueError(f'Message {message_id} is not in conversation "{conversation_name}"')
		# The label is cut to a short line where it is shown, so the whole text can go.
		text = resolve_mentions(message.get('message', ''), message.get('messageParameters'))
		return {'message': text, 'author': message.get('actorDisplayName'), 'conversation': conversation.display_name}

	async def poll_label(conversation_name, poll_id):
		"""Name the poll by its question as Talk holds it under this id."""
		conversation = await _get_conversation(conversation_name)
		poll = await _get_poll(conversation.token, poll_id)
		return {'poll': poll.get('question'), 'conversation': conversation.display_name}

	async def poll_vote_label(conversation_name, poll_id, option_ids):
		"""Name the poll and the options voted for: the call names them only by their index."""
		conversation = await _get_conversation(conversation_name)
		poll = await _get_poll(conversation.token, poll_id)
		options = poll.get('options') or []
		# Hooks see the arguments before they are validated, so one option can come as a bare index.
		indices = option_ids if isinstance(option_ids, list) else [option_ids]
		if not indices or any(not 0 <= int(i) < len(options) for i in indices):
			raise ValueError(f'Poll {poll_id} has no option {option_ids!r}')
		chosen = [str(options[int(i)]) for i in indices]
		return {'poll': poll.get('question'), 'options': chosen, 'conversation': conversation.display_name}

	# --- Conversations & Messages (enhanced existing tools) ---

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_talk_conversations():
		"""
		List all conversations of the current user in the Nextcloud Talk app.
		Returns conversation names and tokens. Other Talk tools take the name or the token.
		:return: list of conversations with name, token, type (one-to-one, group, public, note-to-self, changelog, former one-to-one), unread message count, and last activity (user's timezone)
		"""
		conversations = await nc.talk.get_user_conversations()
		tz_name = await user_timezone_async(nc)
		try:
			tz = pytz.timezone(tz_name) if tz_name else pytz.utc
		except pytz.UnknownTimeZoneError:
			tz = pytz.utc
		return json.dumps([{
			'name': conv.display_name,
			'token': conv.token,
			'type': type_name(conv.conversation_type),
			'unread_messages': conv.unread_messages_count,
			'last_activity': datetime.fromtimestamp(conv.last_activity, tz).isoformat(timespec='minutes'),
		} for conv in conversations])

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_participants(conversation_name: str):
		"""
		List the participants of a conversation in the Nextcloud Talk app: who is in it, their role, whether they are in the call, and their user status.
		Groups and teams added as a whole appear as one participant with actor_type groups or circles.
		A guest who has not set a name is listed by the email address they were invited with, or with an empty name
		if they joined by link or the user is not a moderator (only moderators see the address).
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:return: list of participants, those in the call first, then those online, with name, actor_type (users, groups, circles, guests, emails, federated_users, phones, bots), actor_id, role (owner, moderator, user, guest, user joined by public link, guest moderator), in_call (can stay true for up to about two minutes after someone drops out),
			and status and status_message when Talk provides them (not in conversations of 1000 or more participants, or without the user status app)
		"""
		token = await _get_token(conversation_name)
		participants = await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v4/room/{token}/participants', params={
			'includeStatus': 'true',
		})
		# sorted is stable: within each group Talk's own order is kept
		return json.dumps(sorted((participant_summary(p) for p in participants), key=participant_order))

	@tool
	@impulse(ImpulseRadius.EXTERNAL)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def create_public_conversation(conversation_name: str) -> str:
		"""
		Create a new public conversation in the Nextcloud Talk app
		:param conversation_name: The name of the conversation to create
		:return: The URL of the new conversation
		"""
		conversation = await nc.talk.create_conversation(ConversationType.PUBLIC, room_name=conversation_name)
		return f"{nc.app_cfg.endpoint}/index.php/call/{conversation.token}"

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=conversation_label, highlight=('message',))
	async def send_message_to_conversation(conversation_name: str, message: str):
		"""
		Send a message to a conversation in the Nextcloud Talk app
		:param message: The message to send
		:param conversation_name: The name or token of the conversation to send a message to (obtainable via list_talk_conversations)
		:return: success confirmation
		"""
		conversation = await _get_conversation(conversation_name)
		message_with_ai_note = f"{message}\n\nThis message was sent by Nextcloud AI Assistant."
		await nc.talk.send_message(message_with_ai_note, conversation)
		return "Message sent successfully."

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_messages_in_conversation(
		conversation_name: str,
		n_messages: int = 30,
		since: Optional[str] = None,
		before: Optional[str] = None,
		before_id: Optional[int] = None,
	):
		"""
		List messages of a conversation in the Nextcloud Talk app, newest first.
		In a group or public conversation, "you" in a message means the user only when mentions_you or reply_to_you is true.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param n_messages: The number of messages to receive (at most 200)
		:param since: Optional ISO datetime; only list messages sent after it.
			Without a UTC offset it is read in the user's timezone.
		:param before: Optional ISO datetime; only list messages sent before it.
		:param before_id: Optional message id; only list messages older than it.
			Pass next_before_id of a truncated result, with the same since and before, to get the next, older messages.
		:return: the conversation name, its type, the user's id (you_are), and messages, each with:
			id (needed for reactions and replies);
			timestamp, and sent_at: the same time in the user's timezone;
			actor and actor_id of the author;
			by_you: true if the user wrote it;
			message: text with mentions shown as @name;
			mentions_you: true if it mentions the user or @all, "group" if it mentions a group or team, else false;
			reply_to: display name of the author of the message this one replies to, or null;
			reply_to_you: true if it replies to a message of the user;
			objects: shared files, polls (type talk-poll), deck cards and locations with their ids, if any;
			is_replyable and reactions.
			With since, before or before_id, also truncated: true if more messages may match than were returned,
			and next_before_id: if truncated, the before_id to pass for the older ones.
		"""
		conversation = await _get_conversation(conversation_name)
		user_id = await nc.user
		tz_name = await user_timezone_async(nc)
		tz = profile_timezone(tz_name) or pytz.utc
		paged = bool(since or before or before_id is not None)
		next_before_id = None
		if paged:
			start = since_timestamp('since', since, tz_name) if since else None
			end = since_timestamp('before', before, tz_name) if before else None
			n_messages = min(max(n_messages, 1), TALK_PAGE_SIZE)
			raw, next_before_id = await _messages_between(nc, conversation.token, start, end, before_id, n_messages)
			messages = [TalkMessage(m) for m in raw]
		else:
			messages = await nc.talk.receive_messages(conversation, False, n_messages)

		result = {
			'conversation': conversation.display_name,
			'type': type_name(conversation.conversation_type),
			'you_are': user_id,
			'messages': [message_entry(m, user_id, tz) for m in messages],
		}
		if paged:
			result['truncated'] = next_before_id is not None
			if next_before_id is not None:
				result['next_before_id'] = next_before_id
		return json.dumps(result)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_threads(conversation_name: str, limit: int = 25):
		"""
		List the threads of a conversation in the Nextcloud Talk app, the most recently active first.
		A thread is a titled side discussion that starts from one message; its replies do not show in the main chat.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param limit: The number of threads to return (at most 50)
		:return: the conversation name, the user's id (you_are), and threads, each with:
			thread_id; title; replies: the number of replies;
			last_activity in the user's timezone;
			started_by, started_by_you, and first_message: the message the thread started from (null if it was deleted or has expired);
			last_reply: actor, by_you, message and sent_at of the newest reply, left out when there are no replies;
			if that reply was deleted, its message is null and deleted is true.
		"""
		conversation = await _get_conversation(conversation_name)
		user_id = await nc.user
		tz = profile_timezone(await user_timezone_async(nc)) or pytz.utc
		try:
			threads = await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/chat/{conversation.token}/threads/recent', params={
				'limit': min(max(limit, 1), 50),
			})
		except NextcloudException as e:
			if e.status_code != 404:
				raise
			# The route is missing in Talk before 22, also on the remote server of a federated conversation.
			# Talk also answers 404 when the user is no longer a participant.
			raise ValueError(
				'Talk could not list threads for this conversation; its server may not support threads,'
				' or you are no longer a participant.'
			) from e
		return json.dumps({
			'conversation': conversation.display_name,
			'you_are': user_id,
			'threads': [thread_summary(t, user_id, tz) for t in threads],
		})

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_thread(conversation_name: str, thread_id: int, n_replies: int = 50, before_id: Optional[int] = None):
		"""
		Read one thread of a conversation in the Nextcloud Talk app: the message it started from and its replies, newest first.
		Prefer this over list_messages_in_conversation for a thread, as that mixes the replies of all threads with the main chat.
		In a group or public conversation, "you" in a message means the user only when mentions_you or reply_to_you is true.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param thread_id: The id of the thread (obtainable via list_threads)
		:param n_replies: The number of replies to return (at most 200)
		:param before_id: Optional message id; only return replies older than it.
			Pass next_before_id of a truncated result to get the next, older replies.
		:return: the conversation name, the user's id (you_are), thread_id, title, reply_count: the number of replies in the whole thread,
			first_message: the message the thread started from (null if it has expired), and replies.
			first_message and each reply have:
			id (needed for reactions and replies);
			timestamp, and sent_at: the same time in the user's timezone;
			actor and actor_id of the author; by_you: true if the user wrote it;
			message: text with mentions shown as @name, null if it was deleted (deleted is then true);
			mentions_you: true if it mentions the user or @all, "group" if it mentions a group or team, else false;
			reply_to: display name of the author of the reply this one quotes, or null;
			reply_to_you: true if it quotes a reply of the user;
			objects: shared files, polls (type talk-poll), deck cards and locations with their ids, if any;
			is_replyable and reactions.
			truncated: true if there may be older replies than were returned, and next_before_id: the before_id to pass for them.
		"""
		conversation = await _get_conversation(conversation_name)
		if conversation._raw_data.get('remoteServer'):
			# Talk ignores the thread for these and would answer with the messages of the whole conversation
			raise ValueError('Talk cannot read single threads of a conversation hosted on another server. Use list_messages_in_conversation instead.')
		user_id = await nc.user
		tz = profile_timezone(await user_timezone_async(nc)) or pytz.utc
		try:
			info = await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/chat/{conversation.token}/threads/{thread_id}')
		except NextcloudException as e:
			if e.status_code != 404:
				raise
			# Also the answer of Talk before 22, which has no threads, and to a user who is no longer a participant
			raise ValueError(
				f'No thread {thread_id} in this conversation. Call list_threads and pass a thread_id from there.'
				' If that fails too, the server may not support threads, or you are no longer a participant.'
			) from e
		n_replies = min(max(n_replies, 1), TALK_PAGE_SIZE)
		replies, next_before_id = await _messages_between(nc, conversation.token, None, None, before_id, n_replies, thread_id)
		first = info.get('first')
		result = {
			'conversation': conversation.display_name,
			'you_are': user_id,
			'thread_id': thread_id,
			'title': info['thread'].get('title'),
			'reply_count': info['thread'].get('numReplies', 0),
			'first_message': thread_message_entry(first, thread_id, user_id, tz) if first else None,
			'replies': [thread_message_entry(m, thread_id, user_id, tz) for m in replies],
			'truncated': next_before_id is not None,
		}
		if next_before_id is not None:
			result['next_before_id'] = next_before_id
		return json.dumps(result)

	# --- Read marker ---

	async def mark_reversibility(mark_as=None):
		"""Marking as unread again brings back only the last message, and no notifications about mentions."""
		return Reversibility.REVERSIBLE if mark_as == 'unread' else Reversibility.IRREVERSIBLE

	@tool
	@impulse(ImpulseRadius.SELF)
	@reversibility(mark_reversibility)
	@item_count(1)
	@confirmation_display(labels=conversation_label)
	async def mark_conversation_read_or_unread(conversation_name: str, mark_as: Literal['read', 'unread']):
		"""
		Mark a conversation in the Nextcloud Talk app as read or unread for the current user. Only use it when the user
		asks for it, not after reading messages for them: other participants can see that the messages were read.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param mark_as: 'read' to mark all messages as read, 'unread' to mark the last message as unread, as a reminder to come back to it
		:return: the conversation and its number of unread messages, with a note if nothing was changed
		"""
		conversation = await _get_conversation(conversation_name)
		if waits_in_lobby(conversation):
			raise ValueError(
				'The user is waiting in the lobby of this conversation and cannot see its messages, so nothing was'
				' changed. It can be marked once a moderator has opened the conversation.'
			)
		result = {'conversation': conversation.display_name}
		if mark_as == 'unread' and conversation.unread_messages_count:
			# Talk would mark all but the last message as read
			return json.dumps({
				**result,
				'unread_messages': conversation.unread_messages_count,
				'note': 'The conversation already has unread messages, so nothing was changed.',
			})
		room = await nc.ocs(
			'POST' if mark_as == 'read' else 'DELETE', f'/ocs/v2.php/apps/spreed/api/v1/chat/{conversation.token}/read',
		)
		result['unread_messages'] = room['unreadMessages']
		if mark_as == 'unread' and not room['unreadMessages']:
			result['note'] = 'The conversation has no message that could be marked as unread.'
		return json.dumps(result)

	# --- Reactions ---

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=message_label, highlight=('reaction',))
	async def add_reaction(conversation_name: str, message_id: int, reaction: str):
		"""
		Add an emoji reaction to a message in a Talk conversation
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param message_id: The id of the message to react to (obtainable via list_messages_in_conversation)
		:param reaction: The reaction emoji (e.g. "\U0001f44d", "❤️", "\U0001f389")
		:return: all reactions on the message grouped by emoji
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('POST', f'/ocs/v2.php/apps/spreed/api/v1/reaction/{token}/{message_id}', json={
			'reaction': reaction,
		}))

	@tool
	@impulse(conversation_radius)
	@destructive
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=message_label)
	async def remove_reaction(conversation_name: str, message_id: int, reaction: str):
		"""
		Remove an emoji reaction from a message in a Talk conversation.
		Only your own reactions can be removed.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param message_id: The id of the message (obtainable via list_messages_in_conversation)
		:param reaction: The reaction emoji to remove
		:return: remaining reactions on the message grouped by emoji
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('DELETE', f'/ocs/v2.php/apps/spreed/api/v1/reaction/{token}/{message_id}', json={
			'reaction': reaction,
		}))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_reactions(conversation_name: str, message_id: int, reaction: Optional[str] = None):
		"""
		List all reactions on a message in a Talk conversation
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param message_id: The id of the message (obtainable via list_messages_in_conversation)
		:param reaction: Optional emoji to filter for a specific reaction
		:return: reactions grouped by emoji, each containing a list of actors who reacted
		"""
		token = await _get_token(conversation_name)
		params = {}
		if reaction is not None:
			params['reaction'] = reaction
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/reaction/{token}/{message_id}', params=params))

	# --- Reply to message ---

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=message_label, highlight=('message',))
	async def reply_to_message(conversation_name: str, message_id: int, message: str, silent: bool = False):
		"""
		Send a message as a reply to another message in a Talk conversation.
		The reply will be visually linked to the original message.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param message_id: The id of the message to reply to (must have is_replyable=true, obtainable via list_messages_in_conversation)
		:param message: The reply text
		:param silent: If true, no chat notifications will be sent (default false)
		:return: the sent message with its id and parent reference
		"""
		token = await _get_token(conversation_name)
		message_with_ai_note = f"{message}\n\nThis message was sent by Nextcloud AI Assistant."
		return json.dumps(await nc.ocs('POST', f'/ocs/v2.php/apps/spreed/api/v1/chat/{token}', json={
			'message': message_with_ai_note,
			'replyTo': message_id,
			'silent': silent,
		}))

	# --- Polls ---

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=conversation_label, highlight=('question', 'options'))
	async def create_poll(conversation_name: str, question: str, options: list[str], result_mode: int = 0, max_votes: int = 0):
		"""
		Create a poll in a Talk conversation
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param question: The poll question
		:param options: List of voting options (e.g. ["Yes", "No", "Maybe"])
		:param result_mode: 0 = public (results visible immediately), 1 = hidden (results shown only after closing). Default 0.
		:param max_votes: Maximum options a participant can vote for (0 = unlimited). Default 0.
		:return: the created poll with its id, question, options, and status
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('POST', f'/ocs/v2.php/apps/spreed/api/v1/poll/{token}', json={
			'question': question,
			'options': options,
			'resultMode': result_mode,
			'maxVotes': max_votes,
		}))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_poll(conversation_name: str, poll_id: int):
		"""
		Get the current state and results of a poll
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param poll_id: The id of the poll (obtainable from create_poll, or as the id of an objects entry of type talk-poll in list_messages_in_conversation)
		:return: poll data including question, options (0-based, e.g. [0] refers to the first option, [2] refers to the third option, etc.), votes, status, and who voted
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await _get_poll(token, poll_id))

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=poll_vote_label)
	async def vote_on_poll(conversation_name: str, poll_id: int, option_ids: list[int]):
		"""
		Vote on a poll in a Talk conversation.
		Voting replaces any previous votes by the current user.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param poll_id: The id of the poll
		:param option_ids: List of option indices to vote for (0-based, e.g. [0] to vote for the first option, [0, 2] to vote for first and third)
		:return: updated poll data with vote counts and own votes
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('POST', f'/ocs/v2.php/apps/spreed/api/v1/poll/{token}/{poll_id}', json={
			'optionIds': option_ids,
		}))

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=poll_label)
	async def close_poll(conversation_name: str, poll_id: int):
		"""
		Close a poll so no more votes can be cast. Only the poll creator or a moderator can close a poll.
		Once closed, full results become visible to all participants.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param poll_id: The id of the poll to close
		:return: final poll data with complete vote counts and details
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('DELETE', f'/ocs/v2.php/apps/spreed/api/v1/poll/{token}/{poll_id}'))

	# --- File sharing ---

	async def shared_tree_count(file_path=None, count_limit=None):
		"""Sharing a folder exposes everything in it."""
		return await count_shared_tree(nc, file_path, count_limit)

	@tool
	@impulse(conversation_radius)
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(shared_tree_count)
	@confirmation_display(labels=shared_file_label, highlight=('caption',))
	async def share_file_to_conversation(conversation_name: str, file_path: str, caption: Optional[str] = None):
		"""
		Share a file from Nextcloud Files into a Talk conversation.
		The file will appear as a rich message in the chat.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param file_path: Path to the file in the user's Nextcloud files (e.g. "/Documents/report.pdf")
		:param caption: Optional caption text to display with the shared file
		:return: the created share
		"""
		token = await _get_token(conversation_name)
		payload = {
			'shareType': 10,
			'shareWith': token,
			'path': file_path,
		}
		if caption is not None:
			caption_with_ai_note = f"{caption}\n\nShared by Nextcloud AI Assistant."
			payload['talkMetaData'] = json.dumps({'caption': caption_with_ai_note})
		return json.dumps(await nc.ocs('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares', json=payload))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_shared_items(conversation_name: str, object_type: str, limit: int = 100):
		"""
		List items of a specific type that have been shared in a Talk conversation.
		For a grouped overview across all types, use list_shared_items_overview instead.
		Note: polls have their own dedicated tools (get_poll, vote_on_poll); for polls the
		dedicated tools are usually more direct than listing them through this one.
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param object_type: The kind of shared item to list. One of "file", "media",
			"audio", "voice", "poll", "location", "deckcard", "recording", "o-talk", "other".
		:param limit: Maximum number of results (default 100, max 200)
		:return: list of chat messages containing shared items of the requested type with their metadata
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/chat/{token}/share', params={
			'objectType': object_type,
			'limit': limit,
		}))

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_shared_items_overview(conversation_name: str, limit: int = 7):
		"""
		Get an overview of all types of shared items in a Talk conversation (files, media, polls, etc.)
		:param conversation_name: The name or token of the conversation (obtainable via list_talk_conversations)
		:param limit: Maximum items per category (default 7)
		:return: shared items grouped by type (audio, file, media, poll, etc.)
		"""
		token = await _get_token(conversation_name)
		return json.dumps(await nc.ocs('GET', f'/ocs/v2.php/apps/spreed/api/v1/chat/{token}/share/overview', params={
			'limit': limit,
		}))

	return [
		list_talk_conversations,
		list_participants,
		create_public_conversation,
		send_message_to_conversation,
		list_messages_in_conversation,
		list_threads,
		get_thread,
		mark_conversation_read_or_unread,
		add_reaction,
		remove_reaction,
		list_reactions,
		reply_to_message,
		create_poll,
		get_poll,
		vote_on_poll,
		close_poll,
		share_file_to_conversation,
		list_shared_items,
		list_shared_items_overview,
	]

def get_category_name():
	return "Talk"

async def is_available(nc: AsyncNextcloudApp):
	return 'spreed' in await nc.capabilities
