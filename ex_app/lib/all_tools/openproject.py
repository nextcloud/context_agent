# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio

from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from typing import Optional

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, Reversibility, confirmation_display, impulse, item_count, read_only, reversibility


async def get_tools(nc: AsyncNextcloudApp):
	async def work_package_label(project_id, assignee_id=None):
		"""Name the project, and the assignee if any, by what OpenProject holds under the ids."""
		if not assignee_id:
			project_name = await get_project_name(project_id)
			return {'project': project_name} if project_name is not None else None
		project_name, assignee_name = await asyncio.gather(get_project_name(project_id), get_assignee_name(project_id, assignee_id))
		if project_name is None or assignee_name is None:
			return None
		return {'project': project_name, 'assignee': assignee_name}

	async def get_project_name(project_id):
		projects = await nc.ocs('GET', '/ocs/v2.php/apps/integration_openproject/api/v1/projects')
		# keyed by project id, which JSON turns into an object
		projects = projects.values() if isinstance(projects, dict) else projects
		return next((project['name'] for project in projects if project['id'] == int(project_id)), None)

	async def get_assignee_name(project_id, assignee_id):
		assignees = await nc.ocs('GET', f'/ocs/v2.php/apps/integration_openproject/api/v1/projects/{project_id}/available-assignees')
		return next((assignee['name'] for assignee in assignees if assignee['id'] == int(assignee_id)), None)

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_projects():
		"""
		List all projects in OpenProject
		:return: list of projects including project IDs
		"""

		return await nc.ocs('GET', '/ocs/v2.php/apps/integration_openproject/api/v1/projects')

	@tool
	@impulse(ImpulseRadius.SELF)
	@read_only
	async def list_assignees(project_id: int):
		"""
		List all available assignees of a project in OpenProject
		:param project_id: the ID of the project
		:return: list of users that can be assigned, including user IDs
		"""

		return await nc.ocs('GET', f'/ocs/v2.php/apps/integration_openproject/api/v1/projects/{project_id}/available-assignees')

	@tool
	@impulse(ImpulseRadius.GROUP)
	@reversibility(Reversibility.REVERSIBLE)
	@item_count(1)
	@confirmation_display(labels=work_package_label, highlight=('title', 'description'))
	async def create_work_package(project_id: int, title: str, description: Optional[str], assignee_id: Optional[int]):
		"""
		Create a new work package in a given project in OpenProject
		:param project_id: the ID of the project the work package should be created in, obtainable with list_projects
		:param title: The title of the work package
		:param description: The description of the work package
		:param assignee_id: The ID of the user the work package should be assigned to, obtainable via list_assignees
		:return:
		"""

		descrption_with_ai_note = f"{description}\n\nThis work package was created by Nextcloud AI Assistant."

		links = {
							"project": {
								"href": f"/api/v3/projects/{project_id}",
							},
							"status": {
								"href": "/api/v3/statuses/1",
							},
							"type": {
								"href": "/api/v3/types/1",
							}
		}

		if assignee_id:
			links["assignee"] = {
				"href": f"/api/v3/users/{assignee_id}",
			}
		

		json= {
					"body": {
						"_links": links,
						"subject": title,
					},
		}

		if description:
			json["body"]["description"] = {
				"format": "markdown",
				"html": "",
				"raw": descrption_with_ai_note,
			}
		
		await nc.ocs('POST', '/ocs/v2.php/apps/integration_openproject/api/v1/create/work-packages', json=json)

		return True



	return [
		list_projects,
		list_assignees,
		create_work_package
	]

def get_category_name():
	return "OpenProject"

async def is_available(nc: AsyncNextcloudApp):
	return 'integration_openproject' in await nc.capabilities