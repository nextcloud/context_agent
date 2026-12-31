# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import json
from typing import Optional
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.impulse import (
	ImpulseRadius,
	Reversibility,
	confirmation_display,
	destructive,
	impulse,
	item_count,
	read_only,
	reversibility,
)
from ex_app.lib.all_tools.lib.session import nc_request


def read_answer(response):
	"""What Tables answered, or an error with the reason it gave when the request failed"""
	if response.status_code >= 400:
		# a table that does not exist is answered with an empty body
		try:
			body = response.json()
		except ValueError:
			body = None
		message = body.get('message') if isinstance(body, dict) else None
		error = ValueError(f'The Tables request failed with HTTP {response.status_code}: {message or response.reason}')
		# The status lets the agent tell a busy server from a wrong call. Tables also
		# answers 500 when a row does not exist, so that one says nothing about the server.
		if response.status_code != 500:
			error.status_code = response.status_code
		raise error
	return response.json()


async def get_tools(nc: AsyncNextcloudApp):

	TABLES_API = f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1"
	TABLES_HEADERS = {"Content-Type": "application/json", "OCS-APIREQUEST": "true"}

	async def tables_get(path):
		response = await nc_request(nc, 'GET', f"{TABLES_API}{path}", headers=TABLES_HEADERS)
		return read_answer(response)

	async def table_share_radius(table_id):
		"""Who the table was shared out to, by receiver type."""
		radius = ImpulseRadius.SELF
		for share in await tables_get(f'/tables/{int(table_id)}/shares') or []:
			receiver = (share.get('receiverType') or '').lower()
			if receiver in ('group', 'circle'):
				radius = max(radius, ImpulseRadius.GROUP)
			elif receiver == 'user':
				radius = max(radius, ImpulseRadius.INDIVIDUALS)
			else:
				# 'link' and 'remote' both leave the instance, as does anything new.
				radius = max(radius, ImpulseRadius.EXTERNAL)
		return radius

	async def find_table(table_id):
		table = next((t for t in await tables_get('/tables') if t.get('id') == int(table_id)), None)
		if table is None:
			raise ValueError(f'No table with id {table_id!r}')
		return table

	async def table_radius(table_id):
		"""Look the table up to see whether anyone besides the user can reach it."""
		table = await find_table(table_id)
		if table.get('isFederated'):
			return ImpulseRadius.EXTERNAL
		if table.get('isShared'):
			# Somebody else shared this table with us, and Tables tells recipients only
			# that they received it, not who else did -- so assume the wider audience.
			return ImpulseRadius.GROUP
		if not table.get('hasShares'):
			return ImpulseRadius.SELF
		return await table_share_radius(table_id)

	async def table_update_reversibility(title=None, emoji=None):
		"""The title and emoji it replaces are not kept anywhere; archiving can simply be toggled back."""
		return Reversibility.IRREVERSIBLE if title is not None or emoji is not None else Reversibility.REVERSIBLE

	async def find_column(column_id):
		column = await tables_get(f'/columns/{int(column_id)}')
		if not isinstance(column, dict) or column.get('tableId') is None:
			raise ValueError(f'Could not resolve column {column_id!r} to a table')
		return column

	async def column_table_id(column_id):
		return (await find_column(column_id))['tableId']

	async def column_radius(column_id):
		"""A column belongs to a table, and reaches whoever that table reaches."""
		return await table_radius(await column_table_id(column_id))

	async def table_rows(table_id):
		rows = (await find_table(table_id)).get('rowsCount')
		if rows is None:
			raise ValueError(f'Could not read the row count of table {table_id!r}')
		return int(rows)

	async def table_size(table_id):
		"""Deleting a table takes every row with it."""
		return 1 + await table_rows(table_id)

	async def column_size(column_id):
		"""Deleting a column empties its cell in every row of the table."""
		return 1 + await table_rows(await column_table_id(column_id))

	async def row_table_id(row_id):
		row = await tables_get(f'/rows/{int(row_id)}')
		if not isinstance(row, dict) or row.get('tableId') is None:
			raise ValueError(f'Could not resolve row {row_id!r} to a table')
		return row['tableId']

	async def row_radius(row_id):
		"""A row belongs to a table, and reaches whoever that table reaches."""
		return await table_radius(await row_table_id(row_id))

	async def table_label(table_id):
		"""Name the table by what Tables holds under the id, not by a title the model passes."""
		return {'table': (await find_table(table_id)).get('title')}

	async def column_label(column_id):
		column = await find_column(column_id)
		return {'column': column.get('title'), 'table': (await find_table(column['tableId'])).get('title')}

	async def row_label(row_id):
		"""Rows have no name of their own, so the id and its table are all there is to show."""
		return {'row': str(int(row_id)), 'table': (await find_table(await row_table_id(row_id))).get('title')}

	# --- Tables ---

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_tables():
		"""
		List all tables available to the current user in the Nextcloud Tables app
		:return: list of tables with their id, title, emoji, ownership, and column/row counts
		"""
		response = await nc_request(
			nc,
			'GET', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(ImpulseRadius.SELF)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	async def create_table(title: str, emoji: Optional[str] = None, template: Optional[str] = None):
		"""
		Create a new table in the Nextcloud Tables app
		:param title: the title for the new table
		:param emoji: optional emoji icon for the table (single emoji character)
		:param template: optional template to use (e.g. "todo", "members", "weight")
		:return: the created table with its id
		"""
		payload = {'title': title}
		if emoji is not None:
			payload['emoji'] = emoji
		if template is not None:
			payload['template'] = template
		response = await nc_request(
			nc,
			'POST', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json=payload,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(table_radius)
	@reversibility(table_update_reversibility)
	@item_count(1)
	@confirmation_display(labels=table_label)
	async def update_table(table_id: int, title: Optional[str] = None, emoji: Optional[str] = None, archived: Optional[bool] = None):
		"""
		Update a table's properties
		:param table_id: the id of the table to update (obtainable with list_tables)
		:param title: new title for the table
		:param emoji: new emoji icon for the table
		:param archived: set to true to archive the table, false to unarchive
		:return: the updated table
		"""
		payload = {}
		if title is not None:
			payload['title'] = title
		if emoji is not None:
			payload['emoji'] = emoji
		if archived is not None:
			payload['archived'] = archived
		response = await nc_request(
			nc,
			'PUT', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json=payload,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(table_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(table_size)
	@confirmation_display(labels=table_label)
	async def delete_table(table_id: int):
		"""
		Delete a table and all its columns and rows
		:param table_id: the id of the table to delete (obtainable with list_tables)
		:return: the deleted table
		"""
		response = await nc_request(
			nc,
			'DELETE', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
		)
		return json.dumps(read_answer(response))

	# --- Columns ---

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_columns(table_id: int):
		"""
		List all columns defined for a table
		:param table_id: the id of the table (obtainable with list_tables)
		:return: list of columns with their id, title, type, subtype, and configuration
		"""
		response = await nc_request(
			nc,
			'GET', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}/columns",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(table_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=table_label)
	async def create_column(
		table_id: int,
		title: str,
		column_type: str,
		subtype: Optional[str] = None,
		mandatory: bool = False,
		description: Optional[str] = None,
		number_prefix: Optional[str] = None,
		number_suffix: Optional[str] = None,
		number_default: Optional[float] = None,
		number_min: Optional[float] = None,
		number_max: Optional[float] = None,
		number_decimals: Optional[int] = None,
		text_default: Optional[str] = None,
		text_max_length: Optional[int] = None,
		selection_options: Optional[str] = None,
		selection_default: Optional[str] = None,
		datetime_default: Optional[str] = None,
		usergroup_default: Optional[str] = None,
		usergroup_multiple_items: Optional[bool] = None,
		usergroup_select_users: Optional[bool] = None,
		usergroup_select_groups: Optional[bool] = None,
		usergroup_select_teams: Optional[bool] = None,
		usergroup_show_user_status: Optional[bool] = None,
	):
		"""
		Create a new column in a table.

		Available column types and their subtypes:
		- "text": subtypes "line" (single line, default), "long" (multi-line), "rich" (rich text), "link" (URL)
		- "number": subtypes None (plain number, default), "stars" (rating 0-5), "progress" (percentage 0-100)
		- "selection": subtypes None (dropdown, default), "check" (checkbox), "multi" (multi-select)
		- "datetime": subtypes None (date and time, default), "date" (date only), "time" (time only)
		- "usergroup": no subtypes

		Type-specific parameters:
		- number columns: number_prefix, number_suffix, number_default, number_min, number_max, number_decimals
		- text columns: text_default, text_max_length
		- selection columns: selection_options (JSON string, e.g. '[{"id": 1, "label": "Option A"}]'), selection_default
		- datetime columns: datetime_default (ISO 8601 format)
		- usergroup columns: set usergroup_select_users / usergroup_select_groups / usergroup_select_teams
		  to True for each entity type the Tables UI should offer in its picker (these are UI hints
		  only — the API itself does NOT enforce them on row writes). usergroup_multiple_items
		  controls whether the UI allows > 1 entry per cell (also UI-only, not server-enforced).
		  usergroup_default is a JSON string matching the row-value shape (defaults to empty).
		  usergroup_show_user_status toggles whether the UI renders an online/away dot (cosmetic).
		  Send all four boolean flags explicitly when creating a usergroup column — leaving them
		  at their None default produces a column the Tables UI treats as misconfigured.

		:param table_id: the id of the table (obtainable with list_tables)
		:param title: the column title
		:param column_type: the column type - one of "text", "number", "selection", "datetime", "usergroup"
		:param subtype: optional subtype (see above for valid values per type)
		:param mandatory: whether this column is required (default false)
		:param description: optional description of the column
		:return: the created column with its id
		"""
		payload = {
			'tableId': table_id,
			'title': title,
			'type': column_type,
			'mandatory': mandatory,
		}
		if subtype is not None:
			payload['subtype'] = subtype
		if description is not None:
			payload['description'] = description
		if number_prefix is not None:
			payload['numberPrefix'] = number_prefix
		if number_suffix is not None:
			payload['numberSuffix'] = number_suffix
		if number_default is not None:
			payload['numberDefault'] = number_default
		if number_min is not None:
			payload['numberMin'] = number_min
		if number_max is not None:
			payload['numberMax'] = number_max
		if number_decimals is not None:
			payload['numberDecimals'] = number_decimals
		if text_default is not None:
			payload['textDefault'] = text_default
		if text_max_length is not None:
			payload['textMaxLength'] = text_max_length
		if selection_options is not None:
			payload['selectionOptions'] = selection_options
		if selection_default is not None:
			payload['selectionDefault'] = selection_default
		if datetime_default is not None:
			payload['datetimeDefault'] = datetime_default
		if usergroup_default is not None:
			payload['usergroupDefault'] = usergroup_default
		if usergroup_multiple_items is not None:
			payload['usergroupMultipleItems'] = usergroup_multiple_items
		if usergroup_select_users is not None:
			payload['usergroupSelectUsers'] = usergroup_select_users
		if usergroup_select_groups is not None:
			payload['usergroupSelectGroups'] = usergroup_select_groups
		if usergroup_select_teams is not None:
			payload['usergroupSelectTeams'] = usergroup_select_teams
		if usergroup_show_user_status is not None:
			payload['usergroupShowUserStatus'] = usergroup_show_user_status
		response = await nc_request(
			nc,
			'POST', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}/columns",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json=payload,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(column_radius)
	# Tables resets every usergroup flag left out of the request, with no history.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=column_label)
	async def update_column(
		column_id: int,
		title: Optional[str] = None,
		mandatory: Optional[bool] = None,
		description: Optional[str] = None,
		usergroup_default: Optional[str] = None,
		usergroup_multiple_items: Optional[bool] = None,
		usergroup_select_users: Optional[bool] = None,
		usergroup_select_groups: Optional[bool] = None,
		usergroup_select_teams: Optional[bool] = None,
		usergroup_show_user_status: Optional[bool] = None,
	):
		"""
		Update a column's properties.

		For usergroup columns, the same six usergroup_* flags accepted by create_column may
		be updated here (e.g. to widen which entity types the UI picker accepts, or to flip
		multi-select on/off). All flags remain UI hints — see create_column for details.

		IMPORTANT: The Tables API resets any usergroup flag NOT included in this request to
		null. To preserve existing usergroup configuration while changing one flag, call
		list_columns first and re-send every usergroup_* flag that should keep its current
		value alongside the one(s) you want to change.

		:param column_id: the id of the column to update (obtainable with list_columns)
		:param title: new title for the column
		:param mandatory: whether this column is required
		:param description: new description for the column
		:return: the updated column
		"""
		payload = {}
		if title is not None:
			payload['title'] = title
		if mandatory is not None:
			payload['mandatory'] = mandatory
		if description is not None:
			payload['description'] = description
		if usergroup_default is not None:
			payload['usergroupDefault'] = usergroup_default
		if usergroup_multiple_items is not None:
			payload['usergroupMultipleItems'] = usergroup_multiple_items
		if usergroup_select_users is not None:
			payload['usergroupSelectUsers'] = usergroup_select_users
		if usergroup_select_groups is not None:
			payload['usergroupSelectGroups'] = usergroup_select_groups
		if usergroup_select_teams is not None:
			payload['usergroupSelectTeams'] = usergroup_select_teams
		if usergroup_show_user_status is not None:
			payload['usergroupShowUserStatus'] = usergroup_show_user_status
		response = await nc_request(
			nc,
			'PUT', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/columns/{column_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json=payload,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(column_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(column_size)
	@confirmation_display(labels=column_label)
	async def delete_column(column_id: int):
		"""
		Delete a column from a table. This also removes all data stored in this column for every row.
		:param column_id: the id of the column to delete (obtainable with list_columns)
		:return: the deleted column
		"""
		response = await nc_request(
			nc,
			'DELETE', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/columns/{column_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
		)
		return json.dumps(read_answer(response))

	# --- Rows ---

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_rows(table_id: int, limit: Optional[int] = None, offset: Optional[int] = None):
		"""
		List all rows in a table with their data.
		Each row includes its id (needed for update_row/delete_row) and data as column-value pairs.
		Use list_columns first to map column IDs to column names.
		:param table_id: the id of the table (obtainable with list_tables)
		:param limit: maximum number of rows to return
		:param offset: number of rows to skip for pagination
		:return: list of rows with id, metadata, and data array of {columnId, value} pairs
		"""
		params = {}
		if limit is not None:
			params['limit'] = limit
		if offset is not None:
			params['offset'] = offset
		response = await nc_request(
			nc,
			'GET', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}/rows",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			params=params,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(table_radius)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=table_label)
	async def create_row(table_id: int, data: str):
		"""
		Create a new row in a table.
		The data parameter must be a JSON object mapping column IDs to their values.
		Use list_columns first to find the column IDs for the target table.

		For usergroup columns, the value MUST be a JSON array of objects, each with keys
		`id` (string) and `type` (integer). Even for single-select columns
		(usergroupMultipleItems=false) a one-element array is required; an empty array []
		clears the cell. `type` is: 0 = user, 1 = group, 2 = team (Circle). No other integers
		are valid — values like type:7 are silently persisted but no Tables UI renders them.
		For type=0, `id` is the bare NC user_id (e.g. "alice"). For type=1, `id` is the
		group_id (e.g. "developers"). For type=2, `id` is the team's `singleId` — a 31-char
		string from the Circles app (e.g. "X4m8PoyzRrfxMcN6EqbTTAGSES7doAO"), NOT the team's
		display name. Display names are not resolved by the server. Example for a usergroup
		column with id 5 containing user `alice` and group `developers`:
		'{"5": [{"id": "alice", "type": 0}, {"id": "developers", "type": 1}]}'

		:param table_id: the id of the table (obtainable with list_tables)
		:param data: JSON object mapping column IDs to values, e.g. '{"1": "some text", "2": 42, "3": "2026-01-15"}'
		:return: the created row
		"""
		parsed_data = json.loads(data)
		response = await nc_request(
			nc,
			'POST', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/tables/{table_id}/rows",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json={'data': parsed_data},
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(row_radius)
	# The values it overwrites are not kept anywhere.
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=row_label)
	async def update_row(row_id: int, data: str, view_id: Optional[int] = None):
		"""
		Update an existing row's data.
		The data parameter must be a JSON object mapping column IDs to their new values.
		Only include columns you want to change.

		For usergroup columns, the value MUST be a JSON array of objects with keys `id`
		(string) and `type` (integer): 0 = user, 1 = group, 2 = team (Circle). An empty
		array [] clears the cell. Other type integers are silently persisted but unusable.
		For type=2 the `id` is the team's `singleId` (31-char string from the Circles app),
		not the team's display name. Example updating column id 5 to a single user:
		'{"5": [{"id": "alice", "type": 0}]}'

		:param row_id: the id of the row to update (obtainable with list_rows)
		:param data: JSON object mapping column IDs to new values, e.g. '{"1": "updated text", "3": "2026-02-20"}'
		:param view_id: optional view id for permission context
		:return: the updated row
		"""
		parsed_data = json.loads(data)
		payload = {'data': parsed_data}
		if view_id is not None:
			payload['viewId'] = view_id
		response = await nc_request(
			nc,
			'PUT', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/rows/{row_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
			json=payload,
		)
		return json.dumps(read_answer(response))

	@tool
	@impulse(row_radius)
	@destructive
	@reversibility(Reversibility.IRREVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=row_label)
	async def delete_row(row_id: int):
		"""
		Delete a row from a table
		:param row_id: the id of the row to delete (obtainable with list_rows)
		:return: the deleted row
		"""
		response = await nc_request(
			nc,
			'DELETE', f"{nc.app_cfg.endpoint}/index.php/apps/tables/api/1/rows/{row_id}",
			headers={"Content-Type": "application/json", "OCS-APIREQUEST": "true"},
		)
		return json.dumps(read_answer(response))

	return [
		list_tables,
		create_table,
		update_table,
		delete_table,
		list_columns,
		create_column,
		update_column,
		delete_column,
		list_rows,
		create_row,
		update_row,
		delete_row,
	]


def get_category_name():
	return "Tables"


async def is_available(nc: AsyncNextcloudApp):
	return 'tables' in await nc.capabilities
