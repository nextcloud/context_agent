# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import os
from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Any

logger = logging.getLogger(__name__)


def load_task_addins(task: str, builtins: dict[str, Callable[[], Any]] | None = None) -> list[Any]:
	"""Load explicitly selected add-ins for one task, in configuration order.

	An external add-in is an installed Python entry point in the
	``context_agent.addins.<task>`` group. It must resolve to a factory
	returning an object implementing that task's interface.
	"""
	names = dict.fromkeys(
		name.strip() for name in os.environ.get(f'CONTEXT_AGENT_{task.upper()}_ADDINS', '').split(',') if name.strip()
	)
	if not names:
		return []

	factories = dict(builtins or {})
	try:
		installed = entry_points(group=f'context_agent.addins.{task}')
	except Exception:
		logger.warning('Could not discover %s add-ins', task)
		installed = ()
	for entry in installed:
		if entry.name not in factories:
			factories[entry.name] = lambda entry=entry: entry.load()()

	addins = []
	for name in names:
		factory = factories.get(name)
		if factory is None:
			logger.warning('Unknown %s add-in: %s', task, name)
			continue
		try:
			addins.append(factory())
		except Exception:
			logger.warning('Could not load %s add-in: %s', task, name)
	return addins
