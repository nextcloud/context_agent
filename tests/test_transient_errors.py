# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A short outage of Nextcloud must not end a run or leave its task running forever.

Run standalone:

	PYTHONPATH=. python tests/test_transient_errors.py

or via pytest when available.
"""
import asyncio
import os
import sys
import tempfile

os.environ.setdefault("APP_ID", "context_agent")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "9081")
os.environ.setdefault("APP_SECRET", "test-secret")
os.environ.setdefault("APP_VERSION", "2.10.0")
os.environ.setdefault("NEXTCLOUD_URL", "http://127.0.0.1:8080")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# agent.py stores its signing key in the persistent storage on import
os.environ.setdefault("APP_PERSISTENT_STORAGE", tempfile.mkdtemp())

from nc_py_api import NextcloudException  # noqa: E402
from niquests import ConnectionError, ConnectTimeout  # noqa: E402

from ex_app.lib import main, nc_model, transient  # noqa: E402
from ex_app.lib.errors import UserFacingError  # noqa: E402
from ex_app.lib.nc_model import ChatWithNextcloud  # noqa: E402
from langchain_core.messages import HumanMessage  # noqa: E402

RESULT_URL = "/ocs/v2.php/taskprocessing/tasks_provider/7/result"


class FakeNextcloud:
	"""Answers ocs() from a list of planned outcomes per URL, an exception is raised."""

	def __init__(self, plan: dict[str, list]):
		self.plan = plan
		self.calls: list[tuple[str, str, dict | None]] = []

	async def ocs(self, method, path, json=None, **kwargs):
		self.calls.append((method, path, json))
		outcomes = self.plan.get(path)
		outcome = outcomes.pop(0) if outcomes else {}
		if isinstance(outcome, BaseException):
			raise outcome
		return outcome

	async def log(self, level, content):
		pass

	def posted(self, path):
		return [body for method, p, body in self.calls if method == "POST" and p == path]


def bad_gateway():
	return NextcloudException(502, reason="Bad Gateway")


async def no_sleep(seconds):
	pass


def run(coro):
	original = asyncio.sleep
	asyncio.sleep = no_sleep
	try:
		return asyncio.run(coro)
	finally:
		asyncio.sleep = original


class FakeClock:
	"""Replaces time.monotonic, so that a test can let time pass without waiting."""

	def __init__(self):
		self.now = 1000.0

	def monotonic(self):
		return self.now


def with_clock(clock, func):
	original = nc_model.time.monotonic
	nc_model.time.monotonic = clock.monotonic
	try:
		return func()
	finally:
		nc_model.time.monotonic = original


def test_retry_transient_retries_until_success():
	attempts = []

	async def call():
		attempts.append(1)
		if len(attempts) < 3:
			raise bad_gateway()
		return "ok"

	assert run(transient.retry_transient(call, "test")) == "ok"
	assert len(attempts) == 3


def test_retry_transient_raises_other_errors_right_away():
	attempts = []

	async def call():
		attempts.append(1)
		raise NextcloudException(404, reason="Not Found")

	try:
		run(transient.retry_transient(call, "test"))
		raise AssertionError("expected the 404 to be raised")
	except NextcloudException as e:
		assert e.status_code == 404
	assert len(attempts) == 1


def test_retry_transient_gives_up_after_the_delays():
	attempts = []

	async def call():
		attempts.append(1)
		raise ConnectionError("down")

	try:
		run(transient.retry_transient(call, "test", delays=(1, 1)))
		raise AssertionError("expected the connection error to be raised")
	except ConnectionError:
		pass
	assert len(attempts) == 3


def test_is_transient():
	assert transient.is_transient(NextcloudException(408))
	assert transient.is_transient(NextcloudException(429))
	assert transient.is_transient(bad_gateway())
	assert transient.is_transient(ConnectionError("down"))
	assert not transient.is_transient(NextcloudException(400))
	assert not transient.is_transient(NextcloudException(404))
	assert not transient.is_transient(ValueError("no"))


def test_retry_transient_can_leave_timeouts_alone():
	attempts = []

	async def call():
		attempts.append(1)
		raise NextcloudException(408)

	try:
		run(transient.retry_transient(call, "test", retry_timeouts=False))
		raise AssertionError("expected the timeout to be raised")
	except NextcloudException as e:
		assert e.status_code == 408
	assert len(attempts) == 1


def test_retry_transient_repeats_connect_timeouts_also_without_timeouts():
	attempts = []

	async def call():
		attempts.append(1)
		if len(attempts) < 2:
			# the request was never sent, so repeating it cannot schedule a duplicate
			raise ConnectTimeout("connect timed out")
		return "ok"

	assert run(transient.retry_transient(call, "test", retry_timeouts=False)) == "ok"
	assert len(attempts) == 2


def handle_task(nc, react):
	original = main.react
	main.react = react
	try:
		run(main._handle_task({"id": 7, "userId": None, "preferStreaming": True}, nc))
	finally:
		main.react = original


def test_result_is_reported_after_a_bad_gateway():
	nc = FakeNextcloud({RESULT_URL: [bad_gateway(), bad_gateway(), {}]})

	async def react(task, nextcloud, stream_output=None):
		return {"output": "the answer"}

	handle_task(nc, react)

	posted = nc.posted(RESULT_URL)
	assert len(posted) == 3
	assert posted[-1]["output"] == {"output": "the answer"}
	assert posted[-1]["errorMessage"] is None


def test_task_fails_when_its_result_cannot_be_reported():
	# e.g. a proxy that refuses a result over its size limit; the smaller error report gets through
	nc = FakeNextcloud({RESULT_URL: [NextcloudException(413, reason="Payload Too Large"), {}]})

	async def react(task, nextcloud, stream_output=None):
		return {"output": "the answer"}

	handle_task(nc, react)

	posted = nc.posted(RESULT_URL)
	assert len(posted) == 2
	assert posted[0]["output"] == {"output": "the answer"}
	assert posted[1]["output"] is None
	assert posted[1]["errorMessage"]


def test_error_is_reported_after_a_bad_gateway():
	nc = FakeNextcloud({RESULT_URL: [bad_gateway(), {}]})

	async def react(task, nextcloud, stream_output=None):
		raise RuntimeError("boom")

	handle_task(nc, react)

	posted = nc.posted(RESULT_URL)
	assert len(posted) == 2
	assert posted[-1]["output"] is None
	assert posted[-1]["errorMessage"] == "boom"


def test_polling_goes_on_after_a_bad_gateway():
	poll_url = "/ocs/v1.php/taskprocessing/task/1"
	nc = FakeNextcloud({
		"/ocs/v1.php/taskprocessing/schedule": [{"task": {"id": 1, "status": "STATUS_SCHEDULED"}}],
		poll_url: [
			bad_gateway(),
			{"task": {"id": 1, "status": "STATUS_SUCCESSFUL", "output": {"output": "hi", "tool_calls": "[]"}}},
		],
	})
	# the fake client is no AsyncNextcloudApp, so skip the field validation
	model = ChatWithNextcloud.model_construct(nc=nc)
	original = nc_model.log

	async def quiet_log(nc, level, content):
		pass

	nc_model.log = quiet_log
	try:
		result = run(model._agenerate([HumanMessage(content="hello")]))
	finally:
		nc_model.log = original

	assert result.generations[0].message.content == "hi"
	assert len([c for c in nc.calls if c[1] == poll_url]) == 2


def test_scheduling_is_not_repeated_after_a_timeout():
	nc = FakeNextcloud({"/ocs/v1.php/taskprocessing/schedule": [NextcloudException(408)]})
	model = ChatWithNextcloud.model_construct(nc=nc)
	original = nc_model.log

	async def quiet_log(nc, level, content):
		pass

	nc_model.log = quiet_log
	try:
		run(model._schedule_task({"input": "hello"}))
		raise AssertionError("expected scheduling to fail")
	except Exception as e:
		assert str(e) == "Failed to schedule task"
	finally:
		nc_model.log = original

	assert len(nc.posted("/ocs/v1.php/taskprocessing/schedule")) == 1


def test_scheduling_is_not_repeated_after_a_gateway_timeout():
	# the proxy stopped waiting, Nextcloud may have scheduled the task anyway
	nc = FakeNextcloud({"/ocs/v1.php/taskprocessing/schedule": [NextcloudException(504, reason="Gateway Timeout")]})
	model = ChatWithNextcloud.model_construct(nc=nc)
	original = nc_model.log

	async def quiet_log(nc, level, content):
		pass

	nc_model.log = quiet_log
	try:
		run(model._schedule_task({"input": "hello"}))
		raise AssertionError("expected scheduling to fail")
	except Exception as e:
		assert str(e) == "Failed to schedule task"
	finally:
		nc_model.log = original

	assert len(nc.posted("/ocs/v1.php/taskprocessing/schedule")) == 1


def test_scheduling_is_repeated_after_a_connect_timeout():
	schedule_url = "/ocs/v1.php/taskprocessing/schedule"
	nc = FakeNextcloud({schedule_url: [ConnectTimeout("connect timed out"), {"task": {"id": 1, "status": "STATUS_SCHEDULED"}}]})
	model = ChatWithNextcloud.model_construct(nc=nc)
	original = nc_model.log

	async def quiet_log(nc, level, content):
		pass

	nc_model.log = quiet_log
	try:
		task = run(model._schedule_task({"input": "hello"}))
	finally:
		nc_model.log = original

	assert task.id == 1
	assert len(nc.posted(schedule_url)) == 2


def test_polling_gives_up_at_the_deadline_when_polls_time_out():
	clock = FakeClock()
	poll_url = "/ocs/v1.php/taskprocessing/task/1"
	polls = []

	class HangingNextcloud(FakeNextcloud):
		async def ocs(self, method, path, json=None, **kwargs):
			if path == poll_url:
				polls.append(1)
				# nc_py_api raises a 408 once its request timeout of 30s is over
				clock.now += 30
				raise NextcloudException(408)
			return await super().ocs(method, path, json, **kwargs)

	nc = HangingNextcloud({"/ocs/v1.php/taskprocessing/schedule": [{"task": {"id": 1, "status": "STATUS_SCHEDULED"}}]})
	# the fake client is no AsyncNextcloudApp, so skip the field validation
	model = ChatWithNextcloud.model_construct(nc=nc, TIMEOUT=120)
	original = nc_model.log

	async def quiet_log(nc, level, content):
		pass

	warnings = []
	original_warning = nc_model.logger.warning
	nc_model.logger.warning = warnings.append
	nc_model.log = quiet_log
	try:
		with_clock(clock, lambda: run(model._agenerate([HumanMessage(content="hello")])))
		raise AssertionError("expected the run to time out")
	except UserFacingError as e:
		assert "timed out" in str(e)
	finally:
		nc_model.log = original
		nc_model.logger.warning = original_warning

	# 120s at 30s per poll, not 120s / POLL_WAIT_TIME polls
	assert len(polls) == 4, len(polls)
	# only the first of the failing polls is logged
	assert len(warnings) == 1, warnings


if __name__ == "__main__":
	for name, func in list(globals().items()):
		if name.startswith("test_") and callable(func):
			func()
			print(f"ok {name}")
