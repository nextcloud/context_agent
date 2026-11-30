# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
from langchain_core.tools import tool
from nc_py_api import AsyncNextcloudApp

from ex_app.lib.all_tools.lib.impulse import ImpulseRadius, impulse, read_only
from ex_app.lib.all_tools.lib.task_processing import run_task

# Which registered task type(s) can serve each output format. The taskprocessing
# registry is the authoritative source for this: an app capability alone does
# not prove that the app's provider registered its task types on this instance.
# The office_docgen ExApp serves the same inputs (text, target_format) and the
# same "file" output as richdocuments, so either one can be used. richdocuments
# is listed first and wins when both are registered.
TEXT_DOCUMENT_TASK_TYPES = ("richdocuments:text_to_text_document", "office_docgen:text_to_document")
SPREADSHEET_TASK_TYPES = ("richdocuments:text_to_spreadsheet_document", "office_docgen:text_to_spreadsheet")

FORMAT_TASK_TYPES = {
    "text document": TEXT_DOCUMENT_TASK_TYPES,
    "pdf": TEXT_DOCUMENT_TASK_TYPES,
    "spreadsheet": SPREADSHEET_TASK_TYPES,
    "excel spreadsheet": SPREADSHEET_TASK_TYPES,
	"slides": ("marp_slides:slide_deck_generation", "richdocuments:slide_deck_generation"),
}


def servable_formats(tasktypes):
    """The formats for which at least one of the required task types is registered."""
    return [
        name
        for name, task_types in FORMAT_TASK_TYPES.items()
        if any(task_type in tasktypes for task_type in task_types)
    ]


def quoted_formats(formats):
    """The formats as a quoted list: "text document", "pdf" and "slides"."""
    if len(formats) < 2:
        return f'"{formats[0]}"' if formats else ""
    return ", ".join(f'"{name}"' for name in formats[:-1]) + f' and "{formats[-1]}"'


def pick_task_type(candidates, tasktypes):
    """The first candidate task type that is registered on this instance."""
    return next((task_type for task_type in candidates if task_type in tasktypes), candidates[0])


async def get_tools(nc: AsyncNextcloudApp):
    tasktypes = (await nc.ocs("GET", "/ocs/v2.php/taskprocessing/tasktypes"))["types"].keys()
    available_formats = servable_formats(tasktypes)
    registered_task_types = set(tasktypes)
    if not available_formats:
        # No task type on this instance can generate any of the formats.
        return []

    async def generate_document(input: str, format: str) -> str:
        if format not in available_formats:
            return (
                f'The requested format "{format}" is not available for document generation on this instance. '
                f"Available formats: {quoted_formats(available_formats)}."
            )

        url = (
            await nc.ocs(
                "GET",
                "/ocs/v2.php/apps/app_api/api/v1/info/nextcloud_url/absolute",
                json={"url": "ocs/v2.php/apps/assistant/api/v1/task"},
            )
        )["absolute_url"]

        match format:
            case "text document":
                tasktype = pick_task_type(TEXT_DOCUMENT_TASK_TYPES, registered_task_types)
                task_input = {"text": input, "target_format": "docx"}

            case "pdf":
                tasktype = pick_task_type(TEXT_DOCUMENT_TASK_TYPES, registered_task_types)
                task_input = {"text": input, "target_format": "pdf"}

            case "spreadsheet":
                tasktype = pick_task_type(SPREADSHEET_TASK_TYPES, registered_task_types)
                task_input = {"text": input, "target_format": "ods"}

            case "excel spreadsheet":
                tasktype = pick_task_type(SPREADSHEET_TASK_TYPES, registered_task_types)
                task_input = {"text": input, "target_format": "xlsx"}

            case "slides":
                # Prefer the slides ExApp's deck task when its type is registered
                # server-side, fall back to richdocuments' deck task otherwise.
                # Both answer with the "slide_deck" output key.
                tasktypes = (await nc.ocs("GET", "/ocs/v2.php/taskprocessing/tasktypes"))["types"].keys()
                if "marp_slides:slide_deck_generation" in tasktypes:
                    tasktype = "marp_slides:slide_deck_generation"
                    task_input = {
                        "prompt": input,
                    }
                else:
                    tasktype = "richdocuments:slide_deck_generation"
                    task_input = {
                        "text": input,
                    }
                task = await run_task(nc, tasktype, task_input)
                return f"{url}/{task.id}/output-file/{task.output['slide_deck']}/download"

        task = await run_task(nc, tasktype, task_input)
        return f"{url}/{task.id}/output-file/{task.output['file']}/download"

    # The docstring is the model-facing contract, so it only offers the formats
    # this instance can actually generate.
    generate_document.__doc__ = (
        f"Generate an office document based on a description of what it should contain\n"
        f":param input: the instructions for what the document should contain\n"
        f":param format: the format of the generated file, allowed values are {quoted_formats(available_formats)}\n"
        f":return: a download link to the generated document"
    )

    return [
        tool(impulse(ImpulseRadius.SELF)(read_only(generate_document))),
    ]


def get_category_name():
    return "Office document generation"


async def is_available(nc: AsyncNextcloudApp):
    tasktypes = (await nc.ocs("GET", "/ocs/v2.php/taskprocessing/tasktypes"))["types"].keys()
    return bool(servable_formats(tasktypes))
