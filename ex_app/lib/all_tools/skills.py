# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later

import asyncio
import logging
import math
import re
import unicodedata
from collections import Counter
from urllib.parse import quote

from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp
from nc_py_api._exceptions import NextcloudExceptionNotFound
from packaging.version import Version

from ex_app.lib.all_tools.lib.decorator import timed_memoize
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, impulse, item_count, read_only, reversibility
from ex_app.lib.logger import log

# Skills follow the agentskills.io spec: each skill is a folder under
# "<Assistant folder>/Context Agent/Skills/<skillName>/" with a SKILL.md file
# containing YAML frontmatter (name, description) plus a markdown body.
# The Assistant app exposes OCS endpoints to list/load/store skills.

MINIMUM_ASSISTANT_VERSION = '3.5.0'
LIST_STORE_SKILLS_URL = '/ocs/v2.php/apps/assistant/api/v1/skills'
LOAD_SKILL_URL = '/ocs/v2.php/apps/assistant/api/v1/skills/{skillName}'
MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_CONTENT_LENGTH = 50_000

# skills are cached in the Assistant side for 24 hours backed by etags
# this cache interval is only a delay in cases where the skill is manually
# updated or added in the filesystem
SKILLS_CACHE_TTL = 5 * 60


class AgentFacingError(Exception):
	"""This exception's message would be returned to the agent to understand its mistake"""
	...


def __validate_skill_name(skill_name: str) -> str:
	if not skill_name or not skill_name.strip():
		raise AgentFacingError('Skill name cannot be empty')
	skill_name = skill_name.strip()

	if len(skill_name) > MAX_SKILL_NAME_LENGTH:
		raise AgentFacingError(
			f'Skill name exceeds {MAX_SKILL_NAME_LENGTH} character limit '
			f'({len(skill_name)} chars)'
		)
	return skill_name


async def __assistant_supports_skills(nc: AsyncNextcloudApp) -> bool:
	try:
		caps = await nc.capabilities
		version = caps['assistant']['version']
		return Version(version) >= Version(MINIMUM_ASSISTANT_VERSION)
	except Exception:
		return False


@timed_memoize(SKILLS_CACHE_TTL)
async def list_skills_metadata(nc: AsyncNextcloudApp) -> list[dict[str, str]]:
	"""
	Fetch each skill's name and description from the assistant app.
	Returns an empty list if the endpoint is unavailable or no skills exist.
	"""
	try:
		res = await nc.ocs('GET', LIST_STORE_SKILLS_URL)
	except NextcloudExceptionNotFound:
		return []
	except Exception as e:
		return []

	skills = res.get('skills') if isinstance(res, dict) else None
	if not isinstance(skills, list):
		return []
	return [
		{'name': str(s.get('name', '')), 'description': str(s.get('description', ''))}
		for s in skills
		if isinstance(s, dict) and s.get('name')
	]


# Ignore common request words when scoring. Explicit skill names always take priority.
_STOP_WORDS = frozenset("""
a an the to from of on at by are you me my need i have has be it is or and how so do
as can we that for this in with want our should if when into no then what use about
all which not but your will also would where there must each they their out some these like its any just up
der die das den dem des ein eine einer einem einen eines ist sind für und oder von im
auf mit am zu ich du mir wir bitte wie kann kannst soll als es aus bei um möchte
""".split())


def _terms(text: str):
	"""Match single terms and adjacent pairs, e.g. 'release notes'."""
	# Fold simple plurals in the index only. Name matching and loading use the original spelling.
	words = [
		w[:-1] if len(w) > 4 and w.endswith('s') and not w.endswith('ss') else w
		for w in re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', text).casefold())
		if len(w) > 1 and w not in _STOP_WORDS
	]
	yield from words
	yield from zip(words, words[1:])


def rank_skills(skills: list[dict[str, str]], query: str) -> list[dict[str, str]]:
	"""Rank the caller's metadata with BM25, breaking ties by skill name."""
	query = query.strip().casefold()
	names = {query, *re.findall(r'`([^`\n]+)`', query), *re.findall(r'(?<!\w)\$([\w.-]+)', query)}
	terms = set(_terms(query))
	frequency = Counter()
	matches = []
	total = 0
	for skill in skills:
		doc = Counter(_terms(skill['name'] + ' ' + skill['description']))
		length = doc.total()
		total += length
		# Only retain terms that can contribute to this query's score.
		hits = {term: doc[term] for term in terms.intersection(doc)}
		frequency.update(hits.keys())
		if hits or skill['name'].casefold() in names:
			matches.append((skill, length, hits))

	average = total / len(skills) if total else 1
	idf = {term: math.log((len(skills) + 1) / (count + 0.5)) for term, count in frequency.items()}

	def key(match):
		skill, length, hits = match
		norm = 1.2 * (0.25 + 0.75 * length / average)
		score = math.fsum(idf[t] * count / (count + norm) for t, count in hits.items())
		name = skill['name']
		return name.casefold() not in names, -score, name.casefold(), name

	return [skill for skill, _, _ in sorted(matches, key=key)]


def select_skill_lines(skills: list[dict[str, str]], query: str, space: int) -> str:
	hint = (
		"For each part of the request, call load_skill directly for a matching name shown below. "
		"Do not search again to confirm a listed match. If a part is still uncovered, "
		"call search_skills for that part. You can search again with different keywords.\n"
	)
	directory = (
		"Skill search results for this request (all names, some descriptions). "
		"Call load_skill directly for every matching name below. "
		"Search only for missing information or if explicitly asked.\n"
	)
	if space < min(len(hint), len(directory)):
		return ''
	ranked = rank_skills(skills, query)
	if skills and not ranked:
		# Only label the directory as complete when every name fits.
		remaining = space - len(directory) - sum(len(s['name']) + 3 for s in skills)
		if remaining < 0:
			return hint if len(hint) <= space else ''
		lines = [directory]
		for skill in sorted(skills, key=lambda s: len(s['description'])):
			line = f"- {skill['name']}"
			extra = ': ' + skill['description']
			if len(extra) <= remaining:
				line += extra
				remaining -= len(extra)
			lines.append(line + '\n')
		return ''.join(lines)

	if space < len(hint):
		return ''
	lines = [hint]
	space -= len(hint)
	for skill in ranked:
		if space < 4:
			break
		line = f"- {skill['name']}: {skill['description']}\n"
		if len(line) > space:
			line = f"- {skill['name']}\n"
			if len(line) > space:
				continue
		lines.append(line)
		space -= len(line)
	return ''.join(lines)


def get_skill_search(nc: AsyncNextcloudApp):
	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def search_skills(query: str = '', offset: int = 0):
		"""Fallback when no listed skill matches. For listed skills use load_skill directly. Empty query browses all skills. Use next_offset to continue."""
		if offset < 0:
			return {'error': 'Offset cannot be negative'}
		rows = await list_skills_metadata(nc)
		if query.strip():
			rows = await asyncio.to_thread(rank_skills, rows, query)
			if not rows and offset == 0:
				return {
					'skills': [], 'next_offset': None,
					'hint': 'Try a synonym or a broader term, or browse with an empty query.',
				}
		else:
			rows = sorted(rows, key=lambda s: (s['name'].casefold(), s['name']))
		end = offset + 10
		return {'skills': rows[offset:end], 'next_offset': end if end < len(rows) else None}

	return search_skills


async def get_tools(nc: AsyncNextcloudApp):
	async def store_reversibility(skill_name):
		"""A new skill is undone by deleting it, an overwritten one only from its versions."""
		existing = {skill['name'] for skill in await list_skills_metadata(nc)}
		return Reversibility.RECOVERABLE if skill_name in existing else Reversibility.REVERSIBLE

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def load_skill(skill_name: str):
		"""
		Load the full content of a skill (frontmatter + markdown body) by name.
		Use this when one of the skills listed in the system prompt is relevant to
		the user's request and you need its detailed instructions/procedure.
		:param skill_name: The name of the skill (matches the `name` from the system prompt)
		:return: The full SKILL.md content as a string.
		"""
		try:
			skill_name = __validate_skill_name(skill_name)
		except AgentFacingError as e:
			return {'error': str(e)}

		try:
			res = await nc.ocs('GET', LOAD_SKILL_URL.format(skillName=quote(skill_name, safe='')))
		except NextcloudExceptionNotFound:
			return {'error': f'Skill "{skill_name}" not found'}
		except Exception as e:
			await log(
				nc,
				logging.WARNING,
				f"Failed to load skill {skill_name} from user: {await nc.user}'s skills folder, exc: {e}",
			)
			return {'error': f'Failed to load the skill "{skill_name}"'}

		if not isinstance(res, dict) or 'content' not in res:
			return {'error': 'Malformed skill payload returned by the server'}
		return res['content']

	@tool
	@impulse(ImpulseRadius.SELF)
	@reversibility(store_reversibility)
	@item_count(1)
	async def store_skill(skill_name: str, description: str, content: str):
		"""
		Create or overwrite a skill. A skill is a reusable, self-contained markdown
		document teaching the agent how to perform a particular task (procedure,
		checklist, style guide, etc.). Only create a skill when the user explicitly
		asks for one, or when the procedure is clearly reusable across future
		conversations.

		The `description` is shown to the agent in every future system prompt, so it
		should be short and start with "Use this skill when ...".

		The `content` is the markdown body of the skill (frontmatter is added by the
		server automatically from `skill_name` and `description`).

		:param skill_name: A short, human-readable name (max 64 chars)
		:param description: One- or two-sentence description of when this skill applies (max 1024 chars)
		:param content: The markdown body of the skill (max 50,000 chars)
		:return: Status of the operation.
		"""
		try:
			skill_name = __validate_skill_name(skill_name)
		except AgentFacingError as e:
			return {'error': str(e)}

		if not description or not description.strip():
			return {'error': 'Skill description cannot be empty'}
		if len(description) > MAX_DESCRIPTION_LENGTH:
			return {
				'error': f'Skill description exceeds {MAX_DESCRIPTION_LENGTH} character limit '
				f'({len(description)} chars)',
			}
		if not content or not content.strip():
			return {'error': 'Skill content cannot be empty'}
		if len(content) > MAX_CONTENT_LENGTH:
			return {
				'error': f'Skill content exceeds {MAX_CONTENT_LENGTH} character limit '
				f'({len(content)} chars)',
			}

		try:
			res = await nc.ocs(
				'POST',
				LIST_STORE_SKILLS_URL,
				json={
					'skillName': skill_name,
					'description': description,
					'content': content,
				},
				response_type='json',
			)
		except Exception as e:
			await log(
				nc,
				logging.WARNING,
				f"Failed to store skill {skill_name} in user: {await nc.user}'s skills folder, exc: {e}",
			)
			return {'error': f'Failed to store the skill {skill_name}'}

		# invalidate the cached skills list for this user so the next system
		# prompt reflects the new/updated skill
		await list_skills_metadata.cache_invalidate(nc)

		action = res.get('action') if isinstance(res, dict) else None
		return {'status': 'success', 'action': action or 'stored', 'skill_name': skill_name}

	return [load_skill, store_skill]


def get_category_name():
	return 'Skills'


async def is_available(nc: AsyncNextcloudApp):
	return await __assistant_supports_skills(nc)
