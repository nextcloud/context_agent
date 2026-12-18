# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduling and polling the model's tasks survive a busy server; other errors still fail fast."""
import asyncio
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APP_ID", "context_agent")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "9081")
os.environ.setdefault("APP_SECRET", "test-secret")
os.environ.setdefault("APP_VERSION", "2.13.0")
os.environ.setdefault("NEXTCLOUD_URL", "http://127.0.0.1:8080")
os.environ.setdefault("APP_PERSISTENT_STORAGE", tempfile.mkdtemp())

from langchain_core.messages import HumanMessage  # noqa: E402
from nc_py_api import AsyncNextcloudApp, NextcloudException  # noqa: E402

from ex_app.lib import nc_model  # noqa: E402
from ex_app.lib.errors import UserFacingError  # noqa: E402
from ex_app.lib.nc_model import NEXTCLOUD_UNAVAILABLE_MESSAGE, ChatWithNextcloud  # noqa: E402


def task_response(status, output=None):
	return {"task": {"id": 7, "status": status, "output": output}}


class ScriptedApp(AsyncNextcloudApp):
	"""Answers OCS calls from a script: an exception is raised, anything else is returned."""

	def __init__(self, script):
		super().__init__()
		self.script = list(script)
		self.calls = []

	async def ocs(self, method, path, **kwargs):
		self.calls.append(path)
		answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
		if isinstance(answer, Exception):
			raise answer
		return answer

	async def log(self, *args, **kwargs):
		pass


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
	async def sleep(_seconds):
		pass
	monkeypatch.setattr(nc_model.asyncio, "sleep", sleep)


def generate(app):
	model = ChatWithNextcloud(nc=app)
	return asyncio.run(model.ainvoke([HumanMessage("hi")]))


def test_a_bad_gateway_while_scheduling_is_retried():
	app = ScriptedApp([
		NextcloudException(502, "Bad Gateway"),
		task_response("STATUS_SCHEDULED"),
		task_response("STATUS_SUCCESSFUL", {"output": "hello"}),
	])
	assert generate(app).content == "hello"
	assert app.calls.count("/ocs/v1.php/taskprocessing/schedule") == 2


def test_an_unavailable_server_while_polling_is_retried():
	app = ScriptedApp([
		task_response("STATUS_SCHEDULED"),
		NextcloudException(503, "Service Unavailable"),
		NextcloudException(504, "Gateway Timeout"),
		task_response("STATUS_SUCCESSFUL", {"output": "hello"}),
	])
	assert generate(app).content == "hello"


def test_a_server_that_stays_unavailable_ends_with_a_readable_error():
	app = ScriptedApp([NextcloudException(502, "Bad Gateway")])
	with pytest.raises(UserFacingError) as error:
		generate(app)
	assert error.value.user_facing_message == NEXTCLOUD_UNAVAILABLE_MESSAGE
	assert app.calls.count("/ocs/v1.php/taskprocessing/schedule") == 20


def test_polling_a_server_that_stays_unavailable_ends_with_a_readable_error():
	app = ScriptedApp([task_response("STATUS_SCHEDULED"), NextcloudException(503, "Service Unavailable")])
	with pytest.raises(UserFacingError) as error:
		generate(app)
	assert error.value.user_facing_message == NEXTCLOUD_UNAVAILABLE_MESSAGE


def test_a_wrong_request_fails_fast():
	app = ScriptedApp([NextcloudException(404, "Not Found")])
	with pytest.raises(NextcloudException):
		generate(app)
	assert len(app.calls) == 1

	app = ScriptedApp([task_response("STATUS_SCHEDULED"), NextcloudException(400, "Bad Request")])
	with pytest.raises(Exception, match="Nextcloud error when polling task"):
		generate(app)
	assert len(app.calls) == 2


def test_an_unavailable_server_while_streaming_is_retried():
	app = ScriptedApp([
		task_response("STATUS_SCHEDULED"),
		NextcloudException(502, "Bad Gateway"),
		task_response("STATUS_SUCCESSFUL", {"output": "hello"}),
	])

	async def stream():
		return ''.join([chunk.content async for chunk in ChatWithNextcloud(nc=app).astream([HumanMessage("hi")])])

	assert asyncio.run(stream()) == "hello"
