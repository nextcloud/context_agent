# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import datetime

import pytz
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	always_confirm,
	confirmation_labels,
	destructive,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.tz import get_timezone, starts_at_timestamp, user_timezone_async


async def get_tools(nc: AsyncNextcloudApp):

	async def scheduled_task_label(id):
		"""Name the Scheduled Task by the title the assistant holds for this id."""
		# The assistant keeps the title on the task's chat session, not on the task itself,
		# and answers for sessions in plain JSON rather than OCS.
		sessions = await nc.ocs('GET', '/ocs/v2.php/apps/assistant/chat/sessions', params={'isAssignment': 'true'}, response_type='json')
		title = next((session.get('title') for session in sessions if session.get('assignment_id') == int(id)), None)
		# A session without a title names nothing, so the task is shown as it was before.
		return {'scheduled_task': title} if title else None

	@tool
	@impulse(ImpulseRadius.SELF)
	@always_confirm
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def create_scheduled_task(title: str, prompt: str, recurrence_rule: str, timezone: str|None = None, starts_at: None|str = None, config: RunnableConfig = None):
		"""
		Create a Scheduled Task for the assistant that will be carried out autonomously.
		The user will still have to approve sensitive actions.
		For example, the user could ask to transcribe new files in a certain folder every hour. Then the
		prompt argument for this tool would be "Transcribe new files in folder /Audio" and the recurrence_rule would be "FREQ=HOURLY".
		After having created the Scheduled Task, let the user know that the Scheduled Task will run in a newly created chat session.
		:param title: A title for the Scheduled Task, e.g. "Transcribe audio files" -- This is only for the user's reference and has no effect on the execution of the Scheduled Task.
		:param prompt: The instructions for the agent carrying out the Scheduled Task (Do not tell it to create a scheduled task here, as this is the instruction that runs as the scheduled task already. So instead of "Create a scheduled task to do X", just pass "Do X" here)
		:param recurrence_rule: An RRule compliant with RFC 5545 that defines the recurrence rule for the Scheduled Task. For example "FREQ=DAILY;INTERVAL=1" to run the Scheduled Task every day, an empty string as the recurrence_rule means the task does not repeat.
		:param starts_at: A date time string in ISO 8601 format in the user's local time that defines when the Scheduled Task should start. For example "2025-01-01T09:00:00". It is interpreted in the given timezone. If not provided, the Scheduled Task will start immediately.
		:param timezone: Timezone (e.g., 'America/New_York'). Defaults to the user's profile timezone; used to interpret starts_at. Must be a valid IANA timezone name when supplied.
		:return:
		"""

		tz = get_timezone(timezone) if timezone is not None else await user_timezone_async(nc)
		assignment = {
			'title': title,
			'prompt': prompt,
			'recurrence': recurrence_rule,
			'startsAt': starts_at_timestamp(starts_at, tz) if starts_at is not None else datetime.datetime.now(datetime.UTC).timestamp(),
			'timezone': tz
		}
		# The task this is created in; calls through the MCP server have none.
		# config is annotated as RunnableConfig and not RunnableConfig|None, as LangChain only injects it for that exact type.
		origin_task_id = (config or {}).get('configurable', {}).get('__ocp_task_id')
		if origin_task_id is not None:
			assignment['originTaskId'] = origin_task_id
		await nc.ocs('POST', f'/ocs/v2.php/apps/assistant/assignments', json=assignment)

		return True

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_scheduled_tasks():
		"""
		List all assistant Scheduled Tasks by the current user.
		:return:
		"""

		return await nc.ocs('GET', f'/ocs/v2.php/apps/assistant/assignments')

	@tool
	@impulse(ImpulseRadius.SELF)
	@always_confirm
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_labels(scheduled_task_label)
	async def update_scheduled_task(id: int, prompt: None|str = None, recurrence_rule: None|str = None, timezone: str|None = None, starts_at: None|str = None):
		"""
		Update a assistant Scheduled Task
		:param id: The ID of the Scheduled Task to update, you can obtain this from the list_scheduled_tasks tool
		:param prompt: The instructions for the AI carrying out the Scheduled Task. Pass `None` to leave this unchanged. (Do not tell the other AI to create a scheduled task here, as this is the instruction that runs as the scheduled task already. So instead of "Create a scheduled task to do X", just pass "Do X" here)
		:param recurrence_rule: An RRule compliant with RFC 5545 that defines the recurrence rule for the Scheduled Task. For example "FREQ=DAILY;INTERVAL=1" to run the Scheduled Task every day. An empty string means, it does not repeat. Pass `None` to leave this unchanged.
		:param timezone: A new timezone for the Scheduled Task (e.g., 'America/New_York'), also used to interpret starts_at. Must be a valid IANA timezone name. Pass `None` to leave this unchanged.
		:param starts_at: A date time string in ISO 8601 format in the user's local time that defines when the Scheduled Task should start. For example "2025-01-01T09:00:00". It is interpreted in the given timezone, or the user's profile timezone if none is given. Pass `None` to leave this unchanged.
		:return:
		"""

		# only send a timezone when one was given explicitly, so the stored one is left unchanged otherwise
		tz = get_timezone(timezone) if timezone is not None else None
		starts_at_ts = None
		if starts_at is not None:
			starts_at_ts = starts_at_timestamp(starts_at, tz or await user_timezone_async(nc))
		return await nc.ocs('PATCH', f'/ocs/v2.php/apps/assistant/assignments/{id}', json={
			'prompt': prompt,
			'recurrence': recurrence_rule,
			'startsAt': starts_at_ts,
			'timezone': tz
		})

	@tool
	@impulse(ImpulseRadius.SELF)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_labels(scheduled_task_label)
	async def delete_scheduled_task(id: int):
		"""
		Delete a recurring Assistant Scheduled Task
		:param id: The ID of the Scheduled Task to delete, you can obtain this from the list_scheduled_tasks tool
		:return:
		"""
		return await nc.ocs('DELETE', f'/ocs/v2.php/apps/assistant/assignments/{id}')

	return [
		create_scheduled_task,
		list_scheduled_tasks,
		update_scheduled_task,
		delete_scheduled_task,
	]

def get_category_name():
	return "Assistant Scheduled Tasks"

async def is_available(nc: AsyncNextcloudApp):
	return True