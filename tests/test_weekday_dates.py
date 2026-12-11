# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dates the model reasons from name their weekday.

The system prompt's "Today is ..." and get_current_datetime are what the model
counts from when a user says "next week Thursday"; without the weekday it has to
work that out itself, and gets it wrong by a day often enough to book meetings on
the wrong day.

Run standalone:

	PYTHONPATH=. python tests/test_weekday_dates.py

or via pytest when available. The network layer is stubbed with a fake.
"""
import asyncio
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import datetime_info  # noqa: E402
from ex_app.lib.all_tools.lib.tz import weekday_date  # noqa: E402


class _FakeAsyncNc:
	"""Serves /cloud/user with the given profile timezone."""

	def __init__(self, profile_timezone):
		self.profile_timezone = profile_timezone

	@property
	def user(self):
		async def _u():
			return "weekday-test"

		return _u()

	async def ocs(self, method, path, json=None):
		return {'timezone': self.profile_timezone}


class _FrozenDatetime(datetime):
	"""datetime.now() at 2026-12-11 15:30 (a Friday) wall time in the timezone asked for."""

	@classmethod
	def now(cls, tz=None):
		wall = datetime(2026, 12, 11, 15, 30)
		return tz.localize(wall) if tz is not None else wall


def _current_datetime(profile_timezone):
	tools = {t.name: t for t in asyncio.run(datetime_info.get_tools(_FakeAsyncNc(profile_timezone)))}
	real = datetime_info.datetime
	datetime_info.datetime = _FrozenDatetime
	try:
		return asyncio.run(tools["get_current_datetime"].coroutine())
	finally:
		datetime_info.datetime = real


def test_weekday_date_names_the_weekday():
	assert weekday_date(date(2026, 12, 11)) == "Friday, 2026-12-11"
	assert weekday_date(date(2026, 12, 17)) == "Thursday, 2026-12-17"
	assert weekday_date(date(2027, 1, 3)) == "Sunday, 2027-01-03"


def test_weekday_date_takes_a_datetime_and_leaves_out_the_time():
	assert weekday_date(datetime(2026, 12, 14, 23, 59)) == "Monday, 2026-12-14"


def test_current_datetime_names_the_weekday():
	assert _current_datetime("Europe/Berlin") == "Friday, 2026-12-11 15:30 (Europe/Berlin)"


def test_current_datetime_falls_back_to_utc():
	assert _current_datetime(None) == "Friday, 2026-12-11 15:30 (UTC)"
	assert _current_datetime("Not/AZone") == "Friday, 2026-12-11 15:30 (UTC)"


if __name__ == "__main__":
	failed = 0
	for name, fn in sorted(globals().items()):
		if name.startswith("test_") and callable(fn):
			try:
				fn()
				print(f"PASS {name}")
			except AssertionError as exc:
				failed += 1
				print(f"FAIL {name}: {exc}")
	sys.exit(1 if failed else 0)
