# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Retrying Nextcloud requests that failed for a passing reason.

A short outage of Nextcloud or of the proxy in front of it must not end a run: the
answer it produced would be lost, and a result that is never reported leaves the task
running forever.
"""
import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from nc_py_api import NextcloudException
from niquests import ConnectionError, ReadTimeout, Timeout

from ex_app.lib.logger import logger

# 408 is what nc_py_api raises when a request times out, 504 is a proxy that stopped waiting
# for Nextcloud: either way the request may have been handled. 429 is Nextcloud's rate limit.
TIMEOUT_STATUS_CODES = {408, 504}
TRANSIENT_STATUS_CODES = TIMEOUT_STATUS_CODES | {429, 500, 502, 503}

# Seconds to wait before each retry. They add up to about 4 minutes, which also outlasts
# the rate limit on scheduling tasks (20 per 2 minutes and user).
RETRY_DELAYS = (1, 2, 5, 10, 20, 30, 60, 60, 60)

T = TypeVar('T')


def is_timeout(e: BaseException) -> bool:
	"""Whether the request may have reached Nextcloud before it timed out.

	A connect timeout is no such case: the request was never sent.
	"""
	if isinstance(e, NextcloudException):
		return e.status_code in TIMEOUT_STATUS_CODES
	return isinstance(e, ReadTimeout)


def is_transient(e: BaseException) -> bool:
	if isinstance(e, NextcloudException):
		return e.status_code in TRANSIENT_STATUS_CODES
	return isinstance(e, (ConnectionError, Timeout))


async def retry_transient(
		call: Callable[[], Awaitable[T]],
		what: str,
		delays: tuple[float, ...] = RETRY_DELAYS,
		retry_timeouts: bool = True,
) -> T:
	"""Await call() until it succeeds, retrying after a transient error.

	Other errors are raised right away, the last transient one once the delays are used up.
	Without retry_timeouts, a timed out request is not repeated, for calls that must not run twice.
	Retries are only logged locally: logging to Nextcloud fails during the same outage.
	"""
	for delay in delays:
		try:
			return await call()
		except Exception as e:
			if not is_transient(e) or (not retry_timeouts and is_timeout(e)):
				raise
			logger.warning(f"{what} failed ({e}), retrying in {delay}s")
			await asyncio.sleep(delay)
	return await call()
