# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The confirmation label of the Forms tools: named by what Forms holds under the id.

Run standalone:

	PYTHONPATH=. python tests/test_forms_label.py

or via pytest when available. The network layer is stubbed with fakes.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ex_app.lib.all_tools import forms  # noqa: E402
from ex_app.lib.all_tools.lib.impulse import describe_tool_call  # noqa: E402

API = '/ocs/v2.php/apps/forms/api/v3'
ROUTES = {
	'/forms/7': {'id': 7, 'title': 'Team lunch', 'shares': [], 'access': {}},
}


class _FakeNc:
	async def ocs(self, method, path, json=None):
		assert method == 'GET', f'a label must not change anything, got {method} {path}'
		body = ROUTES.get(path.removeprefix(API))
		if body is None:
			raise RuntimeError('not found')
		return body


def _tools():
	return {t.name: t for t in asyncio.run(forms.get_tools(_FakeNc()))}


def _label(tool_name, **args):
	return asyncio.run(describe_tool_call(_tools()[tool_name], args))


def test_form_tools_name_the_form():
	for name in ('add_question_to_form', 'delete_form', 'update_form_settings'):
		label = _label(name, form_id=7, question_text='Something else', question_type='short', is_anonymous=True)
		assert label == {'form': 'Team lunch'}, (name, label)
		assert list(label) == ['form'], (name, label)


def test_unknown_form_gives_no_label():
	assert _label('delete_form', form_id=99) is None


if __name__ == '__main__':
	for name, fn in list(globals().items()):
		if name.startswith('test_') and callable(fn):
			fn()
			print(f'ok {name}')
