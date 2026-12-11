# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""display_name: other users named the way the current user may see them.

Run standalone:

	PYTHONPATH=. python tests/test_users_display_name.py

or via pytest when available. The OCS layer is stubbed with a fake.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools.lib.users import display_name  # noqa: E402


class _FakeNc:
	def __init__(self, results=None, fail=False):
		self.results = results or []
		self.fail = fail
		self.calls = []

	async def ocs(self, method, path, params=None, **kwargs):
		self.calls.append((method, path, params))
		if self.fail:
			raise RuntimeError('autocomplete failed')
		return self.results


def test_the_exact_account_is_named_not_a_similar_one():
	# the autocomplete matches parts of names too, and lists exact matches first only when it has one
	nc = _FakeNc([{'id': 'jdoe2', 'label': 'Jane Doe'}, {'id': 'jdoe', 'label': 'John Doe'}])
	assert asyncio.run(display_name(nc, 'jdoe')) == 'John Doe'
	assert nc.calls == [('GET', '/ocs/v2.php/core/autocomplete/get', {'search': 'jdoe', 'shareTypes[]': 0, 'limit': 10})]


def test_a_user_the_current_one_may_not_see_stays_an_id():
	assert asyncio.run(display_name(_FakeNc([{'id': 'jdoe2', 'label': 'Jane Doe'}]), 'jdoe')) == 'jdoe'
	assert asyncio.run(display_name(_FakeNc([]), 'jdoe')) == 'jdoe'


def test_a_failing_lookup_stays_an_id():
	assert asyncio.run(display_name(_FakeNc(fail=True), 'jdoe')) == 'jdoe'


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
