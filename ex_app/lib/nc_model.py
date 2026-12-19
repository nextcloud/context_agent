# SPDX-FileCopyrightText: 2024 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import json
import typing
from collections.abc import AsyncIterator
from typing import Optional, Any, Sequence, Union, Callable

from niquests import ConnectionError, Timeout
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import BaseMessage, AIMessage, AIMessageChunk
from langchain_core.messages.tool import default_tool_parser, invalid_tool_call, tool_call
from langchain_core.outputs import ChatResult, ChatGeneration, ChatGenerationChunk
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from nc_py_api import AsyncNextcloudApp, NextcloudException
from nc_py_api.ex_app import LogLvl
from pydantic import BaseModel, Field, ValidationError

from langchain_core.language_models.chat_models import BaseChatModel

from ex_app.lib.errors import UserFacingError, is_server_unavailable
from ex_app.lib.logger import log


TEXT_CHAT_WITH_TOOLS = "core:text2text:chatwithtools"
MULTIMODAL_CHAT_WITH_TOOLS = "core:text2text:multimodal-chatwithtools"
MULTIMODAL_INTERACTION = "core:contextagent:multimodal-interaction"


def extract_text_content(content: Any) -> str:
	"""Extract plain text from a string or multimodal content-part list."""
	if isinstance(content, str):
		return content
	if isinstance(content, list):
		parts = []
		for part in content:
			if isinstance(part, dict) and part.get("type") == "text":
				parts.append(part.get("text", ""))
			elif isinstance(part, str):
				parts.append(part)
		return "".join(parts)
	return ""


def extract_file_ids(content: Any) -> list[int]:
	"""Extract file IDs from a multimodal content-part list."""
	if not isinstance(content, list):
		return []
	file_ids = []
	for part in content:
		if isinstance(part, dict) and part.get("type") == "file" and "file_id" in part:
			file_ids.append(int(part["file_id"]))
	return file_ids


def normalize_history_content(content: Any) -> Any:
	"""Return a plain string or a list of content-part objects, never a mixed list."""
	if not isinstance(content, list):
		return content
	return [{"type": "text", "text": part} if isinstance(part, str) else part for part in content]


def build_multimodal_content(text: str, file_ids: list[int] | None = None, task_id: int | None = None) -> list[dict[str, Any]] | str:
	"""Build multimodal content parts, or plain text when there are no files."""
	if not file_ids:
		return text
	content: list[dict[str, Any]] = [
		({"type": "file", "file_id": file_id} if task_id is None else {"type": "file", "file_id": file_id, "ocp_task_id": task_id})
		for file_id in file_ids
	]
	if text:
		content.append({"type": "text", "text": text})
	return content


class Task(BaseModel):
	id: int
	status: str
	output: dict[str, typing.Any] | None = None
	preferStreaming: bool | None = None
	# Serialized by Nextcloud 33+; the admin-facing `errorMessage` is never exposed over OCS
	userFacingErrorMessage: str | None = None


# Longest wait between two attempts to schedule a task, in seconds
SCHEDULE_MAX_WAIT = 10
NEXTCLOUD_UNAVAILABLE_MESSAGE = "Nextcloud did not respond. Please try again."


def task_failed_error(task: Task) -> UserFacingError:
	"""Turn a failed sub-task into an error that passes the provider's user-facing message on."""
	if task.userFacingErrorMessage:
		return UserFacingError(
			f"Nextcloud TaskProcessing Task failed: {task.userFacingErrorMessage}",
			task.userFacingErrorMessage,
		)
	return UserFacingError("Nextcloud TaskProcessing Task failed")


class Response(BaseModel):
	task: Task

# Custom formatting for chat inputs
class ChatWithNextcloud(BaseChatModel):
	# Create one instance per task: the client is scoped to the task's user
	nc: AsyncNextcloudApp = Field(default_factory=AsyncNextcloudApp)
	tools: Sequence[
		Union[typing.Dict[str, Any], type, Callable, BaseTool]] = []
	TIMEOUT: int = 60 * 30 # 30 minutes
	POLL_WAIT_TIME: int = 5
	STREAMING_POLL_WAIT_TIME: int = 1
	multimodal: bool = False

	def _generate(self, messages: list[BaseMessage], stop: Optional[list[str]] = None, run_manager: Optional[CallbackManagerForLLMRun] = None, **kwargs: Any):
		raise Exception("Use _agenerate instead")

	def _build_task_input(self, messages: list[BaseMessage]) -> dict[str, typing.Any]:
		task_input = dict()

		if messages[0].type == 'system':
			task_input['system_prompt'] = messages[0].content
			messages = messages[1:]

		# The messages were already fitted into the context window, see context_window.py
		# first message cannot be a tool message
		while len(messages) > 0 and messages[0].type == 'tool':
			messages = messages[1:]

		task_input['input'] = ''
		task_input['tool_message'] = []
		task_input['tools'] = json.dumps(self.tools)
		if self.multimodal:
			task_input['input_attachments'] = []

		history = []
		for i, message in enumerate(messages):
			if message.type == 'ai':
				msg = {"role": "assistant", "content": normalize_history_content(message.content)}
				if len(message.tool_calls) > 0:
					msg['tool_calls'] = message.tool_calls
				history.append(json.dumps(msg))
			elif message.type == 'human':
				if len(messages)-1 != i:
					# Earlier turns keep file parts in history content.
					history.append(json.dumps({"role": "human", "content": normalize_history_content(message.content)}))
				else:
					# Current turn: text → input, files → input_attachments.
					task_input['input'] = extract_text_content(message.content)
					if self.multimodal:
						task_input['input_attachments'] = extract_file_ids(message.content)
			elif message.type == 'tool':
				# ToolNode already yields a string or typed content blocks, so this is a safeguard;
				# don't flatten to text, as that would drop non-text blocks
				content = normalize_history_content(message.content)
				if len(messages)-1 != i:
					history.append(json.dumps({"role": "tool", "content": content, "name": message.name, "tool_call_id": message.tool_call_id}))
				else:
					task_input['tool_message'].append({"name": message.name, "content": content, "tool_call_id": message.tool_call_id})
			else:
				print(message)
				raise Exception("Message type not found")

		task_input['history'] = history
		if len(task_input['tool_message']) > 0:
			task_input['tool_message'] = json.dumps(task_input['tool_message'])
		else:
			task_input['tool_message'] = ''

		return task_input

	async def _schedule_task(self, task_input: dict[str, typing.Any], prefer_streaming: bool = False) -> Task:
		nc = self.nc

		await log(nc, LogLvl.DEBUG, task_input)

		task_type = MULTIMODAL_CHAT_WITH_TOOLS if self.multimodal else TEXT_CHAT_WITH_TOOLS

		i = 0
		while i < 20:
			try:
				response = await nc.ocs(
					"POST",
					"/ocs/v1.php/taskprocessing/schedule",
					json={
						"type": task_type,
						"appId": "context_agent",
						"input": task_input,
						"preferStreaming": prefer_streaming,
					},
				)
				break
			except (ConnectionError, Timeout, NextcloudException) as e:
				if not is_server_unavailable(e):
					raise
				await log(nc, LogLvl.DEBUG, f"Ignored error during task scheduling: {e}")
				i += 1
				await asyncio.sleep(min(2 ** i, SCHEDULE_MAX_WAIT))
				continue

		if i >= 20:
			raise UserFacingError("Failed to schedule task", NEXTCLOUD_UNAVAILABLE_MESSAGE)

		try:
			task = Response.model_validate(response).task
			await log(nc, LogLvl.DEBUG, task)
			return task
		except ValidationError as e:
			raise Exception("Failed to parse Nextcloud TaskProcessing task result") from e

	async def _poll_task(self, task_id: int, wait_time: int) -> Task:
		nc = self.nc
		try:
			response = await nc.ocs("GET", f"/ocs/v1.php/taskprocessing/task/{task_id}")
		except (ConnectionError, Timeout, NextcloudException) as e:
			if not is_server_unavailable(e):
				raise Exception("Nextcloud error when polling task") from e
			if getattr(e, 'status_code', None) == 429:
				await log(nc, LogLvl.INFO, "Rate limited during task polling, waiting 10s more")
				await asyncio.sleep(10)
			else:
				await log(nc, LogLvl.DEBUG, f"Ignored error during task polling: {e}")
				await asyncio.sleep(wait_time)
			raise

		try:
			task = Response.model_validate(response).task
			await log(nc, LogLvl.DEBUG, task)
			return task
		except ValidationError as e:
			raise Exception("Failed to parse Nextcloud TaskProcessing task result") from e

	def _task_output_text(self, task: Task) -> str | None:
		if not isinstance(task.output, dict):
			return None
		output = task.output.get('output')
		return output if isinstance(output, str) else None
	def _raw_task_tool_calls(self, task: Task) -> list[dict[str, typing.Any]]:
		if not isinstance(task.output, dict):
			return []
		raw_tool_calls = task.output.get('tool_calls')
		if raw_tool_calls in (None, ''):
			return []
		if isinstance(raw_tool_calls, str):
			parsed_tool_calls = json.loads(raw_tool_calls)
		else:
			parsed_tool_calls = raw_tool_calls
		if not isinstance(parsed_tool_calls, list):
			raise Exception('Invalid "tool_calls" value in Nextcloud TaskProcessing task result')
		return parsed_tool_calls

	def _task_tool_calls(self, task: Task) -> tuple[list[dict[str, typing.Any]], list[dict[str, typing.Any]]]:
		raw_tool_calls = self._raw_task_tool_calls(task)
		if len(raw_tool_calls) == 0:
			return [], []

		if all(isinstance(raw_tool_call, dict) and 'name' in raw_tool_call and 'args' in raw_tool_call for raw_tool_call in raw_tool_calls):
			parsed_tool_calls = []
			invalid_tool_calls = []
			for raw_tool_call in raw_tool_calls:
				args = raw_tool_call.get('args', {})
				if isinstance(args, str):
					try:
						args = json.loads(args)
					except json.JSONDecodeError:
						invalid_tool_calls.append(invalid_tool_call(
							name=raw_tool_call.get('name'),
							args=raw_tool_call.get('args'),
							id=raw_tool_call.get('id'),
							error=None,
						))
						continue
				if not isinstance(args, dict):
					invalid_tool_calls.append(invalid_tool_call(
						name=raw_tool_call.get('name'),
						args=json.dumps(raw_tool_call.get('args')),
						id=raw_tool_call.get('id'),
						error=None,
					))
					continue
				parsed_tool_calls.append(tool_call(
					name=raw_tool_call.get('name') or '',
					args=args,
					id=raw_tool_call.get('id'),
				))
			return parsed_tool_calls, invalid_tool_calls

		return default_tool_parser(raw_tool_calls)

	async def _save_output_attachments(self, task: Task) -> list[dict[str, typing.Any]]:
		"""
		Save the task's output files to the user's Assistant folder and return them as file parts

		Task output files live in appdata and cannot be used by tools, the saved copies in the user's folder can.
		If saving fails (e.g. the Assistant app is missing or too old), the part keeps referencing the task output file.
		"""
		output_attachments = []
		if isinstance(task.output, dict):
			output_attachments = task.output.get('output_attachments') or []
		parts = []
		for file_id in output_attachments:
			try:
				saved = await self.nc.ocs(
					"POST",
					f"/ocs/v2.php/apps/assistant/api/v1/task/{task.id}/file/{int(file_id)}/save",
				)
				parts.append({"type": "file", "file_id": int(saved['fileId'])})
			except Exception as e:
				await log(self.nc, LogLvl.WARNING, f"Failed to save output file {file_id} of task {task.id} to the Assistant folder: {e}")
				parts.append({"type": "file", "file_id": int(file_id), "ocp_task_id": task.id})
		return parts

	async def _task_to_message(self, task: Task) -> AIMessage:
		if not isinstance(task.output, dict) or "output" not in task.output:
			raise Exception('"output" key not found in Nextcloud TaskProcessing task result')

		output_text = task.output['output']
		content: list[dict[str, typing.Any]] | str = await self._save_output_attachments(task)
		if not content:
			content = output_text
		elif output_text:
			content.append({"type": "text", "text": output_text})

		tool_calls, invalid_tool_calls = self._task_tool_calls(task)
		if len(tool_calls) > 0 or len(invalid_tool_calls) > 0:
			message = AIMessage(content, tool_calls=tool_calls, invalid_tool_calls=invalid_tool_calls)
		else:
			message = AIMessage(content)

		return message

	def _stream_delta(self, streamed_output: str, current_output: str) -> str:
		if current_output.startswith(streamed_output):
			return current_output[len(streamed_output):]
		return current_output

	async def _agenerate(
			self,
			messages: list[BaseMessage],
			stop: Optional[list[str]] = None,
			run_manager: Optional[CallbackManagerForLLMRun] = None,
			**kwargs: Any,
	) -> ChatResult:
		task_input = self._build_task_input(messages)
		task = await self._schedule_task(task_input)

		i = 0
		unavailable = False
		wait_time = self.POLL_WAIT_TIME
		# wait for TIMEOUT (one i ^= wait_time sec)
		while task.status != "STATUS_SUCCESSFUL" and task.status != "STATUS_FAILED" and i < self.TIMEOUT / wait_time:
			await asyncio.sleep(wait_time)
			i += 1
			try:
				task = await self._poll_task(task.id, wait_time)
				unavailable = False
			except (ConnectionError, Timeout, NextcloudException) as e:
				if not is_server_unavailable(e):
					raise
				unavailable = True
				i += 2 if getattr(e, 'status_code', None) == 429 else 1
				continue

		if task.status == "STATUS_FAILED":
			raise task_failed_error(task)

		if unavailable:
			raise UserFacingError("Nextcloud did not answer while polling the task", NEXTCLOUD_UNAVAILABLE_MESSAGE)
		if task.status in ("STATUS_RUNNING", "STATUS_SCHEDULED"):
			raise UserFacingError(
				"Nextcloud TaskProcessing Task timed out",
				"The language model did not respond in time. Please try again.",
			)

		message = await self._task_to_message(task)
		return ChatResult(generations=[ChatGeneration(message=message)])

	async def _astream(
			self,
			messages: list[BaseMessage],
			stop: Optional[list[str]] = None,
			**kwargs: Any,
	) -> AsyncIterator[ChatGenerationChunk]:
		task_input = self._build_task_input(messages)
		task = await self._schedule_task(task_input, prefer_streaming=True)

		streamed_output = ''
		streaming_supported = False
		yielded_chunk = False
		i = 0
		unavailable = False
		wait_time = self.STREAMING_POLL_WAIT_TIME

		while task.status not in ("STATUS_SUCCESSFUL", "STATUS_FAILED") and i < self.TIMEOUT / wait_time:
			await asyncio.sleep(wait_time)
			i += 1
			try:
				task = await self._poll_task(task.id, wait_time)
				unavailable = False
			except (ConnectionError, Timeout, NextcloudException) as e:
				if not is_server_unavailable(e):
					raise
				unavailable = True
				i += 10 if getattr(e, 'status_code', None) == 429 else 1
				continue

			current_output = self._task_output_text(task)
			if task.status == "STATUS_RUNNING" and current_output is not None:
				streaming_supported = True
				delta = self._stream_delta(streamed_output, current_output)
				if delta:
					yielded_chunk = True
					yield ChatGenerationChunk(message=AIMessageChunk(content=delta))
				streamed_output = current_output

		if task.status == "STATUS_FAILED":
			raise task_failed_error(task)

		if unavailable:
			raise UserFacingError("Nextcloud did not answer while polling the task", NEXTCLOUD_UNAVAILABLE_MESSAGE)
		if task.status in ("STATUS_RUNNING", "STATUS_SCHEDULED"):
			raise UserFacingError(
				"Nextcloud TaskProcessing Task timed out",
				"The language model did not respond in time. Please try again.",
			)

		final_output = self._task_output_text(task)
		if final_output is None:
			raise Exception('"output" key not found in Nextcloud TaskProcessing task result')

		if not streaming_supported:
			if final_output:
				yielded_chunk = True
				yield ChatGenerationChunk(message=AIMessageChunk(content=final_output))
		else:
			final_delta = self._stream_delta(streamed_output, final_output)
			if final_delta:
				yielded_chunk = True
				yield ChatGenerationChunk(message=AIMessageChunk(content=final_delta))

		tool_calls, invalid_tool_calls = self._task_tool_calls(task)
		content = await self._save_output_attachments(task)

		if content:
			# Append file parts after streamed text so LangChain merges them
			# into the final AIMessage content (attachments are not streamed).
			yielded_chunk = True
			yield ChatGenerationChunk(message=AIMessageChunk(
				content=content,
				tool_calls=tool_calls,
				invalid_tool_calls=invalid_tool_calls,
			))
		elif len(tool_calls) > 0 or len(invalid_tool_calls) > 0:
			yielded_chunk = True
			yield ChatGenerationChunk(message=AIMessageChunk(content='', tool_calls=tool_calls, invalid_tool_calls=invalid_tool_calls))

		if not yielded_chunk:
			yield ChatGenerationChunk(message=AIMessageChunk(content=''))

	def bind_tools(
			self,
			tools: Sequence[
				Union[typing.Dict[str, Any], type, Callable, BaseTool]  # noqa: UP006
			],
			**kwargs: Any,
	) -> Runnable[LanguageModelInput, BaseMessage]:
		return self.model_copy(update={"tools": [convert_to_openai_tool(tool) for tool in tools]})

	def _llm_type(self) -> str:
		return "nextcloud-context-agent"
