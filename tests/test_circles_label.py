# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the team tools: named by what Nextcloud holds under the ids.

Run standalone:

	PYTHONPATH=. python tests/test_circles_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nc_py_api._exceptions import NextcloudExceptionNotFound  # noqa: E402

from ex_app.lib.all_tools import circles  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = '/ocs/v2.php/apps/circles/circles'
ROUTES = {
	f'{API}/c1': {'id': 'c1', 'name': 'app:design', 'displayName': 'Design'},
	f'{API}/c1/members': [
		{'id': 'm1', 'singleId': 's1', 'userId': 'alice', 'userType': 1, 'displayName': 'Alice Smith'},
		{'id': 'm2', 'singleId': 's2', 'userId': 'staff', 'userType': 2, 'displayName': 'Staff'},
	],
}
# who the current user may find in the share dialogs' autocomplete
DIRECTORY = {'bob': 'Bob Jones', 'alice': 'Alice Smith'}


class _FakeNc:
	async def ocs(self, method, path, params=None, **kwargs):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		if path == '/ocs/v2.php/core/autocomplete/get':
			return [{'id': uid, 'label': name} for uid, name in DIRECTORY.items() if params['search'] in uid]
		# the user API only answers admins about other accounts, so labels must not rely on it
		assert not path.startswith('/ocs/v2.php/cloud/users'), path
		# like a server: whatever follows a '?' is the query, not the path
		path = path.split('?')[0]
		if path not in ROUTES:
			raise NextcloudExceptionNotFound()
		return ROUTES[path]


def _tools():
	return {t.name: t for t in asyncio.run(circles.get_tools(_FakeNc()))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_team_tools_name_the_current_team():
	assert _label('update_circle', circle_id='c1', name='Renamed') == {'team': 'Design'}
	assert _label('delete_circle', circle_id='c1') == {'team': 'Design'}


def test_share_names_the_path_and_team():
	assert _label('share_with_circle', path='/Specs', circle_id='c1') == {'file': '/Specs', 'team': 'Design'}


def test_removed_member_is_named_by_the_member_list():
	assert _label('remove_member_from_circle', circle_id='c1', member_id='s1') == {'member': 'Alice Smith', 'team': 'Design'}
	assert _label('remove_member_from_circle', circle_id='c1', member_id='m2') == {'member': 'Staff', 'team': 'Design'}
	assert _label('remove_member_from_circle', circle_id='c1', member_id='nobody') is None


def test_new_user_is_named_by_display_name_or_id():
	assert _label('add_member_to_circle', circle_id='c1', member_id='bob', member_type=1) == {'member': 'Bob Jones', 'team': 'Design'}
	assert _label('add_member_to_circle', circle_id='c1', member_id='ghost') == {'member': 'ghost', 'team': 'Design'}


def test_new_user_id_is_matched_exactly():
	# 'alice?x=1' contains no account id of its own, and must not be named as alice
	label = _label('add_member_to_circle', circle_id='c1', member_id='alice?x=1', member_type=1)
	assert label == {'member': 'alice?x=1', 'team': 'Design'}, label
	assert list(label) == ['member', 'team'], label


def test_other_new_members_are_named_by_id():
	assert _label('add_member_to_circle', circle_id='c1', member_id='staff', member_type=2) == {'member': 'staff', 'team': 'Design'}


def test_unknown_team_gives_no_label():
	assert _label('delete_circle', circle_id='nope') is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
