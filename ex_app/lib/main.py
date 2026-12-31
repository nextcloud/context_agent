# SPDX-FileCopyrightText: 2024 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
import concurrent.futures
import os
import traceback
from contextlib import asynccontextmanager
from json import JSONDecodeError
from threading import Event
import asyncio

from niquests import RequestException
import json
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from nc_py_api import NextcloudApp, NextcloudException, AsyncNextcloudApp
from nc_py_api.ex_app import (
    AppAPIAuthMiddleware,
    LogLvl,
    run_app,
    set_handlers,
    SettingsForm,
    SettingsField,
    SettingsFieldType)

from ex_app.lib.agent import react
from ex_app.lib.errors import UserFacingError
from ex_app.lib.logger import format_exception_with_ocs_body, log, logger
from ex_app.lib.mcp_auth import METADATA_ROUTE, NO_STORE, MCPAuthGate, get_proxy_path, protected_resource_metadata
from ex_app.lib.mcp_server import UserAuthMiddleware, ToolListMiddleware
from ex_app.lib.nc_clients import user_client
from ex_app.lib.transient import retry_transient
from ex_app.lib.provider import provider, multimodal_provider
from ex_app.lib.all_tools.lib.impulse import (
    DEFAULT_DESTRUCTIVE_THRESHOLD,
    DEFAULT_IMPULSE_THRESHOLD,
    DEFAULT_IRREVERSIBLE_FROM,
    DEFAULT_IRREVERSIBLE_THRESHOLD,
    DEFAULT_ITEM_COUNT_THRESHOLD,
    DEFAULT_RELAX_REVERSIBLE_DELETIONS,
    DESTRUCTIVE_THRESHOLD_SETTING_ID,
    IMPULSE_THRESHOLD_SETTING_ID,
    IRREVERSIBLE_FROM_SETTING_ID,
    IRREVERSIBLE_THRESHOLD_SETTING_ID,
    ITEM_COUNT_THRESHOLD_SETTING_ID,
    MCP_ALWAYS_ALLOW_SETTING_ID,
    RELAX_REVERSIBLE_DELETIONS_SETTING_ID,
    ImpulseRadius,
    Reversibility,
)
from ex_app.lib.all_tools.openapi import APP_STATUS_SETTING_ID, register_settings_form, use_settings_form
from ex_app.lib.context_window import CONTEXT_BUDGET_SETTING_ID, DEFAULT_CONTEXT_BUDGET
from ex_app.lib.tools import DEFAULT_TOOL_LOADING_ON_DEMAND, TOOL_LOADING_SETTING_ID, get_categories

PROVIDERS = [provider, multimodal_provider]
PROVIDER_IDS = [p.id for p in PROVIDERS]
TASK_TYPES = [p.task_type for p in PROVIDERS]

from contextvars import ContextVar
from gettext import translation
from fastmcp import FastMCP

mcp = FastMCP(name="nextcloud")
mcp.add_middleware(UserAuthMiddleware())
mcp.add_middleware(ToolListMiddleware(mcp))
http_mcp_app = mcp.http_app("/", transport="http", stateless_http=True)


MCP_METHOD_NOT_ALLOWED = json.dumps({
    "jsonrpc": "2.0",
    "id": "server-error",
    "error": {"code": -32600, "message": "Method Not Allowed: this server does not offer an SSE stream"},
}).encode()


class MCPTransportMiddleware:
    """Smooth over two rough edges of the mounted MCP app.

    1. The MCP app is mounted at /mcp and serves "/", so Starlette answers a bare
       /mcp with a 307 whose Location is rebuilt from the forwarded Host, dropping
       the AppAPI proxy prefix. MCP clients follow redirects, land on Nextcloud
       itself and get a 404, which the MCP SDK surfaces as "Session terminated".
       Serve /mcp directly instead of redirecting to /mcp/.
    2. We run the MCP app stateless, so a standalone GET stream can never carry
       anything: every request gets its own transport and server-initiated
       messages go out over that request's own SSE stream. Left to the SDK the
       GET opens a stream that never emits and never closes, pinning a proxy
       connection per client. Answer 405 instead, which clients handle as
       "no SSE stream offered here".
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in ("/mcp", "/mcp/"):
            if scope["method"] == "GET":
                await send({
                    "type": "http.response.start",
                    "status": 405,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(MCP_METHOD_NOT_ALLOWED)).encode()),
                        (b"allow", b"POST, DELETE"),
                    ],
                })
                await send({"type": "http.response.body", "body": MCP_METHOD_NOT_ALLOWED})
                return
            if scope["path"] == "/mcp":
                scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self.app(scope, receive, send)


fast_app = FastAPI(lifespan=http_mcp_app.lifespan)

app_enabled = Event()
TRIGGER = asyncio.Event()
IDLE_POLLING_INTERVAL = 5
IDLE_POLLING_INTERVAL_WITH_TRIGGER = 5 * 60

LOCALE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "locale")
current_translator = ContextVar("current_translator")
current_translator.set(translation(os.getenv("APP_ID"), LOCALE_DIR, languages=["en"], fallback=True))

def _(text):
    return current_translator.get().gettext(text)

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with exapp_lifespan(app):
        async with http_mcp_app.lifespan(app):
            yield

@asynccontextmanager
async def exapp_lifespan(app: FastAPI):
    set_handlers(
        app,
        enabled_handler,
        trigger_handler=trigger_handler,
    )
    start_bg_task()
    nc = NextcloudApp()
    if nc.enabled_state:
        app_enabled.set()
    yield


APP = FastAPI(lifespan=lifespan)
APP.add_middleware(AppAPIAuthMiddleware)  # set global AppAPI authentication middleware
categories=get_categories()

SETTINGS = SettingsForm(
    id="settings_context_agent",
    section_type="admin",
    section_id="ai",
    title=_("Context Agent"),
    description=_("Find more details on how to set up Context Agent in the Administration documentation."),
    fields=[
        SettingsField(
            id="tool_status",
            title=_("Activate all tools that Context Agent should use"),
            type=SettingsFieldType.MULTI_CHECKBOX,
            default=dict.fromkeys(categories, True),
            options={v: k for k, v in categories.items()},
        ),
        SettingsField(
            id=TOOL_LOADING_SETTING_ID,
            title=_("Load tools on demand"),
            description=_(
                "The descriptions of all tools are sent to the language model with every request and take up"
                " most of the context. When this is checked, Context Agent starts with a few basic tools and"
                " loads the tools of an app or MCP server only when a conversation needs them."
            ),
            type=SettingsFieldType.CHECKBOX,
            default=DEFAULT_TOOL_LOADING_ON_DEMAND,
        ),
        SettingsField(
            id=IMPULSE_THRESHOLD_SETTING_ID,
            title=_("Ask the user to confirm an action from this impulse radius on"),
            description=_(
                "Before Context Agent carries out an action it works out its impulse radius: who gains"
                " access to the item the action touches. Actions that reach at least this far have to be"
                " confirmed by the user, everything below is carried out right away."
            ),
            type=SettingsFieldType.RADIO,
            default=DEFAULT_IMPULSE_THRESHOLD.name.lower(),
            options={
                _("Only me - confirm every action, including read-only ones"): ImpulseRadius.SELF.name.lower(),
                _("Individual people - confirm when named people gain access, e.g. a share with a user"):
                    ImpulseRadius.INDIVIDUALS.name.lower(),
                _("A group - confirm when a group, team or conversation gains access"):
                    ImpulseRadius.GROUP.name.lower(),
                _("Outside this Nextcloud - confirm only when something leaves the instance, e.g. an email"):
                    ImpulseRadius.EXTERNAL.name.lower(),
            },
        ),
        SettingsField(
            id=DESTRUCTIVE_THRESHOLD_SETTING_ID,
            title=_("Ask the user to confirm losing content from this impulse radius on"),
            description=_(
                "Deleting something takes it away without giving anyone access to it, and overwriting it"
                " loses it just the same, so both are judged on their own bar. Pick how far the content"
                " being lost has to reach before Context Agent asks."
            ),
            type=SettingsFieldType.RADIO,
            default=DEFAULT_DESTRUCTIVE_THRESHOLD.name.lower(),
            options={
                _("Only me - confirm every deletion or overwrite"): ImpulseRadius.SELF.name.lower(),
                _("Individual people - confirm losing what named people can see"):
                    ImpulseRadius.INDIVIDUALS.name.lower(),
                _("A group - confirm losing what a group, team or conversation can see"):
                    ImpulseRadius.GROUP.name.lower(),
                _("Outside this Nextcloud - confirm only losing what left the instance"):
                    ImpulseRadius.EXTERNAL.name.lower(),
            },
        ),
        SettingsField(
            id=RELAX_REVERSIBLE_DELETIONS_SETTING_ID,
            title=_("Do not ask about deletions that can be undone directly"),
            description=_(
                "Some deletions can simply be undone, for example removing a share with a user or"
                " group, which can be made again just like it was. When this is checked they are not"
                " judged on the deletion bar above. Content that has to be restored from a trash bin"
                " or from older versions still counts as lost."
            ),
            type=SettingsFieldType.CHECKBOX,
            default=DEFAULT_RELAX_REVERSIBLE_DELETIONS,
        ),
        SettingsField(
            id=IRREVERSIBLE_THRESHOLD_SETTING_ID,
            title=_("Ask the user to confirm actions that cannot be undone from this impulse radius on"),
            description=_(
                "Some actions cannot be taken back: a sent email or message cannot be unsent, a"
                " permanently deleted file is gone. Pick how far such an action has to reach before"
                " Context Agent asks."
            ),
            type=SettingsFieldType.RADIO,
            default=DEFAULT_IRREVERSIBLE_THRESHOLD.name.lower(),
            options={
                _("Only me - confirm every action that cannot be undone"): ImpulseRadius.SELF.name.lower(),
                _("Individual people - confirm when it reaches named people"):
                    ImpulseRadius.INDIVIDUALS.name.lower(),
                _("A group - confirm when it reaches a group, team or conversation"):
                    ImpulseRadius.GROUP.name.lower(),
                _("Outside this Nextcloud - confirm only when it reaches outside the instance"):
                    ImpulseRadius.EXTERNAL.name.lower(),
            },
        ),
        SettingsField(
            id=IRREVERSIBLE_FROM_SETTING_ID,
            title=_("Treat as impossible to undo"),
            description=_("Which actions the bar above applies to."),
            type=SettingsFieldType.RADIO,
            default=DEFAULT_IRREVERSIBLE_FROM.name.lower(),
            options={
                _("Only actions that are gone for good"): Reversibility.IRREVERSIBLE.name.lower(),
                _("Also actions that can only be restored from a trash bin or a version history"):
                    Reversibility.RECOVERABLE.name.lower(),
            },
        ),
        SettingsField(
            id=ITEM_COUNT_THRESHOLD_SETTING_ID,
            title=_("Ask the user to confirm when an action changes more than this many items"),
            description=_(
                "Counts everything that is created, changed, deleted or sent to, including the"
                " contents of folders, across all actions Context Agent wants to carry out at once."
                " Reading does not count."
            ),
            type=SettingsFieldType.NUMBER,
            default=DEFAULT_ITEM_COUNT_THRESHOLD,
        ),
        SettingsField(
            id=CONTEXT_BUDGET_SETTING_ID,
            title=_("Maximum size of a request to the language model, in tokens"),
            description=_(
                "This covers the instructions, the descriptions of the enabled tools and the conversation."
                " When a conversation no longer fits, the oldest messages are replaced by a summary and"
                " long tool results are shortened. Set this somewhat below the context window of your"
                " language model, to leave room for its answer. With all tools enabled, their descriptions"
                " alone take up more than 20000 tokens. Roughly four characters make one token."
            ),
            type=SettingsFieldType.NUMBER,
            default=DEFAULT_CONTEXT_BUDGET,
        ),
        SettingsField(
            id="here_api",
            title=_("API Key HERE"),
            description=_("Set the API key for the HERE public transport routing"),
            type=SettingsFieldType.PASSWORD,
            default="",
            placeholder=_("API key"),
        ),
		SettingsField(
            id="mcp_config",
            title=_("MCP Config"),
            description=_("JSON configuration for the MCP. Structured as {\"service_name\": {\"url\": \"https://service.url\",\"transport\": \"streamable_http\"}}. Add \"trust_annotations\": true to a service to let the read-only and destructive hints it declares for its tools decide when to ask for confirmation; only do this for services you trust. For more details view the documentation for context_agent."),
            type=SettingsFieldType.TEXT,
            default="",
            placeholder="{\"weather\": {\"url\": \"https://weather.internet/mcp\",\"transport\": \"streamable_http\"}}",
        ),
        SettingsField(
            id=MCP_ALWAYS_ALLOW_SETTING_ID,
            title=_("MCP tools that never need confirmation"),
            description=_(
                "Context Agent cannot tell what an MCP tool does, so it asks the user to confirm every"
                " call to one, unless its service is set to trust_annotations in the MCP config. List the names of MCP tools you trust, separated by commas, to let them"
                " run without asking, or enter * to allow all MCP tools."
            ),
            type=SettingsFieldType.TEXT,
            default="",
            placeholder="get_forecast, get_alerts",
        ),
        SettingsField(
            id=APP_STATUS_SETTING_ID,
            title=_("Offer the APIs of these apps as tools"),
            description=_(
                "With the OCS API Viewer app installed, Context Agent detects the apps that publish an"
                " OpenAPI description and have no tools of their own above, and can call each of their"
                " endpoints as a tool. Apps show up here once a user they are enabled for has used Context"
                " Agent. Every endpoint becomes a tool, so check only the apps you need: their descriptions"
                " count towards the maximum request size. Calls that change something are always confirmed."
            ),
            type=SettingsFieldType.MULTI_CHECKBOX,
            default={},
            options={},
        ),
        ]
)
# Registered again with a checkbox for each newly detected app
use_settings_form(SETTINGS)


async def enabled_handler(enabled: bool, nc: AsyncNextcloudApp) -> str:
    # This will be called each time application is `enabled` or `disabled`
    # NOTE: `user` is unavailable on this step, so all NC API calls that require it will fail as unauthorized.
    await log(nc, LogLvl.INFO, f"enabled={enabled}")
    if enabled:
        for p in PROVIDERS:
            await nc.providers.task_processing.register(p)
        app_enabled.set()
        await log(nc, LogLvl.WARNING, f"App enabled: {nc.app_cfg.app_name}")

        await register_settings_form(nc)
        pref_settings = json.loads(await nc.appconfig_ex.get_value('tool_status', default = "{}"))
        for key in categories.keys(): # populate new settings values
            if key not in pref_settings:
                pref_settings[key] = True
        await nc.appconfig_ex.set_value('tool_status', json.dumps(pref_settings))

    else:
        for p in PROVIDERS:
            await nc.providers.task_processing.unregister(p.id)
        app_enabled.clear()
        await log(nc, LogLvl.WARNING, f"App disabled: {nc.app_cfg.app_name}")
    # In case of an error, a non-empty short string should be returned, which will be shown to the NC administrator.
    return ""


async def background_thread_task():
    nc = AsyncNextcloudApp()
    await log(nc, LogLvl.INFO, "Task polling started")

    while True:
        if not app_enabled.is_set():
            await asyncio.sleep(5)
            continue

        try:
            response = await nc.providers.task_processing.next_task(PROVIDER_IDS, TASK_TYPES)
            if not response or not 'task' in response:
                async with NUM_RUNNING_TASKS_LOCK:
                    no_tasks_running = NUM_RUNNING_TASKS == 0
                if no_tasks_running:
                    # if there are no running tasks we will get a trigger
                    await wait_for_task()
                else:
                    # otherwise, wait with fast frequency
                    await asyncio.sleep(2)
                continue
        except (NextcloudException, RequestException, JSONDecodeError) as e:
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.WARNING, "Error fetching the next task " + tb_str)
            await wait_for_task(5)
            continue
        except Exception as e:  # noqa
            # Anything unexpected must not end the polling loop, or no task would be picked up anymore
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.ERROR, "Unexpected error fetching the next task " + tb_str)
            await wait_for_task(5)
            continue

        task = response["task"]
        try:
            await log(nc, LogLvl.INFO, 'New Task incoming')
            await log(nc, LogLvl.DEBUG, str(task))
            await log(nc, LogLvl.INFO, str({
                'type': task.get('type'),
                'input': task['input']['input'],
                'confirmation': task['input']['confirmation'],
                'conversation_token': '<skipped>',
                'memories': task['input'].get('memories', None),
                'user_instructions': task['input'].get('user_instructions', None),
                'output_mode': task['input'].get('output_mode', None),
                'input_attachments': task['input'].get('input_attachments', None),
            }))
        except Exception as e:  # noqa
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.WARNING, "Error logging the incoming task " + tb_str)
        # Tasks are not run in a TaskGroup: one failing task would cancel the group and stop the polling loop
        running_task = asyncio.create_task(handle_task(task, nc))
        RUNNING_TASKS.add(running_task)
        running_task.add_done_callback(RUNNING_TASKS.discard)

# Keep strong references to running tasks, the event loop only holds weak ones
RUNNING_TASKS: set[asyncio.Task] = set()
BG_TASK: asyncio.Task | None = None

NUM_RUNNING_TASKS_LOCK = asyncio.Lock()
NUM_RUNNING_TASKS = 0

async def report_result(
        nc: AsyncNextcloudApp,
        task_id: int,
        output: dict | None = None,
        error_message: str | None = None,
        user_facing_error_message: str | None = None,
):
    """Report the result of a task, retrying transient errors.

    Not nc_py_api's report_result: it ignores every error, and a result that is
    never delivered leaves the task running forever.
    """
    await retry_transient(
        lambda: nc.ocs(
            "POST",
            f"/ocs/v2.php/taskprocessing/tasks_provider/{task_id}/result",
            json={
                "taskId": task_id,
                "output": output,
                "errorMessage": error_message,
                "userFacingErrorMessage": user_facing_error_message,
            },
        ),
        f"Reporting the result of task {task_id}",
    )


async def report_error(nc: AsyncNextcloudApp, task_id: int, e: Exception):
    """Report a failed task, passing on the user-facing error message when we have one."""
    # The user-facing message is only picked up by Nextcloud 33+, older versions ignore it.
    await report_result(
        nc,
        task_id,
        error_message=str(e),
        user_facing_error_message=e.user_facing_message if isinstance(e, UserFacingError) else None,
    )


async def handle_task(task, nc: AsyncNextcloudApp):
    global NUM_RUNNING_TASKS
    async with NUM_RUNNING_TASKS_LOCK:
        NUM_RUNNING_TASKS += 1
    try:
        await _handle_task(task, nc)
    except Exception as e:  # noqa
        # Last resort, _handle_task should already have reported everything
        try:
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.ERROR, "Unhandled error while processing a task: " + tb_str)
        except Exception:
            pass
    finally:
        async with NUM_RUNNING_TASKS_LOCK:
            NUM_RUNNING_TASKS -= 1


async def _handle_task(task, nc: AsyncNextcloudApp):
    try:
        stream_updates_enabled = task.get('preferStreaming', None) is True
        stream_update_failed = False

        async def stream_output(intermediate_output):
            nonlocal stream_update_failed
            if not stream_updates_enabled or stream_update_failed:
                return
            try:
                await nc.ocs(
                    "POST",
                    f"/ocs/v2.php/taskprocessing/tasks_provider/{task['id']}/stream-result",
                    json={"output": intermediate_output},
                )
            except (NextcloudException, RequestException) as stream_err:
                stream_update_failed = True
                tb_str = await format_exception_with_ocs_body(stream_err)
                await log(nc, LogLvl.WARNING, "Error streaming intermediate task result: " + tb_str)

        # The client is shared by all tasks of the user and closed once they stop
        # coming; see nc_clients
        async with user_client(task['userId'] or None) as nextcloud:
            output = await react(task, nextcloud, stream_output=stream_output if stream_updates_enabled else None)
    except Exception as e:  # noqa
        try:
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.ERROR, "Error: " + tb_str)
            await report_error(nc, task["id"], e)
        except Exception as report_err:  # noqa
            tb_str = await format_exception_with_ocs_body(report_err)
            await log(nc, LogLvl.WARNING, "Error in reporting the error: " + tb_str)
        return
    try:
        await report_result(nc, task["id"], output)
    except Exception as e:
        try:
            tb_str = await format_exception_with_ocs_body(e)
            await log(nc, LogLvl.ERROR, "Error trying to report the task result: " + tb_str)
            # an error is smaller than the result and may still get through, the task must not stay running
            await report_error(nc, task["id"], e)
        except Exception:
            pass



def start_bg_task():
    global BG_TASK
    BG_TASK = asyncio.get_event_loop().create_task(background_thread_task())
    BG_TASK.add_done_callback(_restart_bg_task)


def _restart_bg_task(task: asyncio.Task):
    # The polling loop never returns on its own, so if it ended, restart it to keep picking up tasks
    if task.cancelled():
        # cancelled on shutdown
        return
    exc = task.exception()
    if exc is not None:
        tb_str = ''.join(traceback.format_exception(exc))
    else:
        tb_str = "returned without an error"
    logger.error("Task polling stopped unexpectedly, restarting it: " + tb_str)
    asyncio.get_event_loop().call_later(5, start_bg_task)

# Trigger event is available starting with nextcloud v33
async def trigger_handler(providerId: str):
    # now runs in the same thread as the task processing, which is why we can use asyncio.Event
    global TRIGGER
    TRIGGER.set()

# Waits for interval seconds or IDLE_POLLING_INTERVAL seconds
# but can return earlier when TRIGGER event is received from nextcloud
# if the trigger event is received, IDLE_POLLING_INTERVAL is set to IDLE_POLLING_INTERVAL_WITH_TRIGGER
async def wait_for_task(interval = None):
    global TRIGGER
    global IDLE_POLLING_INTERVAL
    global IDLE_POLLING_INTERVAL_WITH_TRIGGER
    if interval is None:
        interval = IDLE_POLLING_INTERVAL
    try:
        await asyncio.wait_for(TRIGGER.wait(), timeout=interval)
        # In case we received the event, we change the polling interval
        IDLE_POLLING_INTERVAL = IDLE_POLLING_INTERVAL_WITH_TRIGGER
    except asyncio.TimeoutError:
        pass
    TRIGGER.clear()


@APP.get(METADATA_ROUTE)
async def mcp_protected_resource_metadata(request: Request):
    metadata = await protected_resource_metadata(get_proxy_path(request.scope["headers"]))
    if metadata is None:
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=503, headers=NO_STORE)
    return JSONResponse(metadata, headers=NO_STORE)


APP.mount("/mcp", MCPAuthGate(http_mcp_app))
APP.add_middleware(MCPTransportMiddleware)

if __name__ == "__main__":
    # Wrapper around `uvicorn.run`.
    # You are free to call it directly, with just using the `APP_HOST` and `APP_PORT` variables from the environment.
    run_app("main:APP", log_level="trace")
