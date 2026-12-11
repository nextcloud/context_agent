# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the share tools: named by what Nextcloud holds under the share id.

Run standalone:

	PYTHONPATH=. python tests/test_shares_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api._exceptions import NextcloudExceptionNotFound  # noqa: E402

from ex_app.lib.all_tools import shares  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = '/ocs/v2.php/apps/files_sharing/api/v1/shares'
ROUTES = {
	f'{API}/1': [{'id': '1', 'share_type': 0, 'path': '/Reports/Q3.pdf', 'share_with': 'alice', 'share_with_displayname': 'Alice Smith'}],
	f'{API}/2': {'id': '2', 'share_type': 3, 'path': '/Photos', 'share_with': None, 'token': 'abc'},
	f'{API}/3': {'id': '3', 'share_type': 1, 'path': '/Team', 'share_with': 'staff', 'share_with_displayname': 'Staff'},
}


class _FakeNc:
	async def ocs(self, method, path, **kwargs):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		if path not in ROUTES:
			raise NextcloudExceptionNotFound()
		return ROUTES[path]


def _tools():
	return {t.name: t for t in asyncio.run(shares.get_tools(_FakeNc()))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_share_tools_name_the_path_and_recipient():
	for name in ('update_share_permissions', 'delete_share'):
		label = _label(name, share_id=1, permissions=1)
		assert label == {'file': '/Reports/Q3.pdf', 'shared_with': 'Alice Smith'}, name
		assert list(label) == ['file', 'shared_with'], name
	assert _label('delete_share', share_id=3) == {'file': '/Team', 'shared_with': 'Staff'}


def test_public_link_has_no_recipient():
	assert _label('delete_share', share_id=2) == {'public_link': '/Photos'}


def test_unknown_share_gives_no_label():
	assert _label('delete_share', share_id=99) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
