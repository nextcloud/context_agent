# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
from typing import Optional
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.audience import share_type_radius
from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, confirmation_display, destructive, impulse, item_count, read_only, reversibility
from ex_app.lib.all_tools.lib.scope import scoped, unscoped


def _form_scope(form_id):
	return 'forms', f'form:{int(form_id)}'


def _forms_scope():
	# a new form is only in scope when the whole app is
	return 'forms', None


async def get_tools(nc: AsyncNextcloudApp):

	async def get_form(form_id):
		return await nc.ocs('GET', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}')

	async def form_radius(form_id):
		"""Who can already fill this form in, read off its shares and access settings."""
		form = await get_form(form_id)
		if not isinstance(form, dict) or 'shares' not in form:
			raise ValueError(f'Could not read the shares of form {form_id!r}')
		radius = ImpulseRadius.SELF
		if (form.get('access') or {}).get('permitAllUsers'):
			# Open to every account on the instance.
			radius = ImpulseRadius.GROUP
		for share in form['shares'] or []:
			radius = max(radius, share_type_radius(share.get('shareType')))
		return radius

	async def form_label(form_id):
		"""Name the form by what Forms holds under this id, not by what the model says it is."""
		form = await get_form(form_id)
		if not isinstance(form, dict) or not form.get('title'):
			raise ValueError(f'Could not read the title of form {form_id!r}')
		return {'form': form['title']}

	async def form_settings_reversibility(expires=None):
		"""The expiry date it replaces is not kept anywhere; the other settings are toggles."""
		return Reversibility.IRREVERSIBLE if expires is not None else Reversibility.REVERSIBLE

	async def form_size(form_id):
		"""Deleting a form takes every submission it collected along with it."""
		payload = await nc.ocs('GET', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}/submissions')
		submissions = payload.get('submissions') if isinstance(payload, dict) else None
		if submissions is None:
			raise ValueError(f'Could not read the submissions of form {form_id!r}')
		return 1 + len(submissions)

	@tool
	@unscoped
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_forms():
		"""
		List all forms created by the current user
		:return: a list of forms with their id, title, and state
		"""
		return await nc.ocs('GET', '/ocs/v2.php/apps/forms/api/v3/forms')

	@tool
	@scoped(_form_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_form_details(form_id: int):
		"""
		Get detailed information about a specific form including questions
		:param form_id: the id of the form (obtainable via list_forms)
		:return: complete form structure with all questions and settings
		"""
		return await get_form(form_id)

	@tool
	@scoped(_forms_scope)
	@impulse(ImpulseRadius.SELF)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def create_form(title: str, description: Optional[str] = None):
		"""
		Create a new form. First creates the form, then updates it with the title and description.
		:param title: the title of the form
		:param description: optional description for the form
		:return: the created form with its id
		"""
		description_with_ai_note = f"{description or ''}\n\n---\n\nThis form was created by Nextcloud AI Assistant."

		# Create the form first
		form = await nc.ocs('POST', '/ocs/v2.php/apps/forms/api/v3/forms')
		form_id = form.get('id')

		# Then update it with the title and description
		key_value_pairs = {
			'title': title,
			'description': description_with_ai_note
		}
		return await nc.ocs('PATCH', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}', json={'keyValuePairs': key_value_pairs})

	@tool
	@scoped(_form_scope)
	@impulse(form_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=form_label)
	async def add_question_to_form(form_id: int, question_text: str, question_type: str, is_required: bool = False, options: Optional[list[str]] = None):
		"""
		Add a question to an existing form
		:param form_id: the id of the form to add the question to (obtainable via list_forms)
		:param question_text: the text of the question
		:param question_type: type of question - one of: 'multiple', 'multiple_unique', 'dropdown', 'short', 'long', 'date', 'datetime', 'time', 'number'
		:param is_required: whether the question is required
		:param options: list of options for multiple choice, dropdown, etc. (required for multiple/dropdown types)
		:return: the created question
		"""
		question = await nc.ocs('POST', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}/questions', json={
			'type': question_type,
			'text': question_text
		})

		question_id = question.get('id')

		# Update isRequired if set
		if is_required:
			await nc.ocs('PATCH', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}/questions/{question_id}', json={
				'keyValuePairs': {'isRequired': is_required}
			})

		# Add options if provided and question type supports them
		if options and question_type in ['multiple', 'multiple_unique', 'dropdown']:
			await nc.ocs('POST', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}/questions/{question_id}/options', json={
				'optionTexts': options
			})

		return question

	@tool
	@scoped(_form_scope)
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def get_form_responses(form_id: int):
		"""
		Get all responses/submissions for a form
		:param form_id: the id of the form (obtainable via list_forms)
		:return: all responses with answers
		"""
		return await nc.ocs('GET', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}/submissions')

	@tool
	@scoped(_form_scope)
	@impulse(form_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(form_size)
	@confirmation_display(labels=form_label)
	async def delete_form(form_id: int):
		"""
		Delete a form
		:param form_id: the id of the form to delete (obtainable via list_forms)
		:return: confirmation of deletion
		"""
		return await nc.ocs('DELETE', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}')

	@tool
	@scoped(_form_scope)
	@impulse(form_radius)
	@reversibility(form_settings_reversibility)
	@item_count(1)
	@confirmation_display(labels=form_label)
	async def update_form_settings(form_id: int, is_anonymous: Optional[bool] = None, submit_multiple: Optional[bool] = None, show_expiration: Optional[bool] = None, expires: Optional[int] = None):
		"""
		Update form settings
		:param form_id: the id of the form to update (obtainable via list_forms)
		:param is_anonymous: whether responses should be anonymous
		:param submit_multiple: whether users can submit multiple times
		:param show_expiration: whether to show when the form expires
		:param expires: expiration timestamp (unix time)
		:return: the updated form
		"""
		key_value_pairs = {}
		if is_anonymous is not None:
			key_value_pairs['isAnonymous'] = is_anonymous
		if submit_multiple is not None:
			key_value_pairs['submitMultiple'] = submit_multiple
		if show_expiration is not None:
			key_value_pairs['showExpiration'] = show_expiration
		if expires is not None:
			key_value_pairs['expires'] = expires

		return await nc.ocs('PATCH', f'/ocs/v2.php/apps/forms/api/v3/forms/{form_id}', json={'keyValuePairs': key_value_pairs})

	return [
		list_forms,
		get_form_details,
		create_form,
		add_question_to_form,
		get_form_responses,
		delete_form,
		update_form_settings
	]

def get_category_name():
	return "Forms"

async def is_available(nc: AsyncNextcloudApp):
	return 'forms' in await nc.capabilities
