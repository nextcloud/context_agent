# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fitting the conversation into the context window, see ex_app/lib/context_window.py"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("APP_ID", "context_agent")
os.environ.setdefault("APP_HOST", "127.0.0.1")
os.environ.setdefault("APP_PORT", "9081")
os.environ.setdefault("APP_SECRET", "test-secret")
os.environ.setdefault("APP_VERSION", "2.9.1")
os.environ.setdefault("NEXTCLOUD_URL", "http://127.0.0.1:8080")
os.environ.setdefault("APP_PERSISTENT_STORAGE", tempfile.mkdtemp())
os.makedirs(os.environ["APP_PERSISTENT_STORAGE"], exist_ok=True)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage  # noqa: E402
from langgraph.graph.message import REMOVE_ALL_MESSAGES  # noqa: E402
from nc_py_api import AsyncNextcloudApp  # noqa: E402

from ex_app.lib.context_window import (  # noqa: E402
    CHARS_PER_TOKEN,
    MIN_CONTEXT_BUDGET,
    OLD_TOOL_OUTPUT_MAX_LENGTH,
    _measure,
    message_size,
    render_transcript,
    render_transcripts,
    select_context,
    split_turns,
    truncate_text,
)
from ex_app.lib.graph import get_graph  # noqa: E402
from ex_app.lib.jsonplus import JsonPlusSerializer  # noqa: E402
from ex_app.lib.memorysaver import MemorySaver  # noqa: E402


def tool_turn(n: int, output: str, calls: int = 1) -> list:
    """A turn in which the user asks, the model calls tools and answers"""
    call_ids = [f"c{n}-{i}" for i in range(calls)]
    return [
        HumanMessage(content=f"question {n}", id=f"h{n}"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"i": i}, "id": cid} for i, cid in enumerate(call_ids)], id=f"a{n}"),
        *[ToolMessage(content=output, name="lookup", tool_call_id=cid, id=f"t{cid}") for cid in call_ids],
        AIMessage(content=f"answer {n}", id=f"r{n}"),
    ]


def test_truncate_text_keeps_head_and_tail():
    text = "".join(f"line {i}\n" for i in range(2000))
    truncated = truncate_text(text, 1000, "lookup")
    assert len(truncated) <= 1000 + 50
    assert truncated.startswith("line 0\n")
    assert truncated.endswith("line 1999\n")
    assert "characters omitted; call lookup again" in truncated


def test_truncate_text_leaves_short_text_alone():
    assert truncate_text("short", 100) == "short"


def test_truncate_json_list_stays_valid():
    data = [{"id": i, "title": f"item {i}"} for i in range(500)]
    truncated = truncate_text(json.dumps(data, indent=2), 2000, "lookup")
    assert len(truncated) <= 2000
    parsed = json.loads(truncated)
    assert parsed[0] == data[0]
    assert parsed[-1] == data[-1]
    marker = next(item for item in parsed if isinstance(item, str))
    assert "items omitted" in marker


def test_truncate_json_object_shortens_its_longest_list():
    data = {
        "count": 300,
        "tickets": [{"id": i, "title": f"ticket {i}"} for i in range(300)],
        "tags": ["a", "b"],
        "warning": "w" * 50,
    }
    truncated = truncate_text(json.dumps(data), 2000, "list_tickets")
    assert len(truncated) <= 2000
    parsed = json.loads(truncated)
    # the other fields are kept as they are
    assert (parsed["count"], parsed["tags"], parsed["warning"]) == (300, ["a", "b"], "w" * 50)
    assert parsed["tickets"][0] == data["tickets"][0]
    assert parsed["tickets"][-1] == data["tickets"][-1]
    marker = next(item for item in parsed["tickets"] if isinstance(item, str))
    assert "items omitted" in marker and "list_tickets" in marker


def test_truncate_json_finds_lists_in_nested_objects():
    data = {"data": {"page": 1, "tickets": [{"id": i, "title": f"ticket {i}"} for i in range(300)]}}
    truncated = truncate_text(json.dumps(data), 2000, "list_tickets")
    assert len(truncated) <= 2000
    parsed = json.loads(truncated)
    tickets = parsed["data"]["tickets"]
    assert parsed["data"]["page"] == 1
    assert (tickets[0], tickets[-1]) == (data["data"]["tickets"][0], data["data"]["tickets"][-1])
    assert any(isinstance(item, str) and "items omitted" in item for item in tickets)


def test_truncate_json_shortens_more_than_one_list():
    data = {"open": [f"open {i}" for i in range(200)], "closed": [f"closed {i}" for i in range(200)]}
    truncated = truncate_text(json.dumps(data), 1500)
    assert len(truncated) <= 1500
    parsed = json.loads(truncated)
    for key in ("open", "closed"):
        assert any("items omitted" in item for item in parsed[key])
        # every list keeps at least one of its items, not only the marker
        assert any("items omitted" not in item for item in parsed[key])


def test_truncate_json_keeps_one_item_of_a_list_that_does_not_fit():
    # Leaving out whole projects is enough here: one stays whole, the other is left out
    data = [
        {"project": f"project {k}", "open_tickets": 300,
         "tickets": [{"id": i, "title": f"ticket {i} of project {k}"} for i in range(300)]}
        for k in range(2)
    ]
    truncated = truncate_text(json.dumps(data), 20000, "list_projects", can_refetch=False)
    assert len(truncated) <= 20000
    parsed = json.loads(truncated)
    projects = [item for item in parsed if isinstance(item, dict)]
    assert len(projects) == 1 and projects[0] in data
    assert any(isinstance(item, str) and "1 of 2 items omitted" in item for item in parsed)


def test_truncate_json_shortens_inner_lists_of_a_single_kept_item():
    data = [{"id": i, "tags": [f"tag {k}" for k in range(500)]} for i in range(2)]
    truncated = truncate_text(json.dumps(data), 3000)
    assert len(truncated) <= 3000
    parsed = json.loads(truncated)
    kept = [item for item in parsed if isinstance(item, dict)]
    assert len(kept) == 1
    assert kept[0]["tags"][0] == "tag 0"
    assert any("items omitted" in tag for tag in kept[0]["tags"])


def test_truncate_json_falls_back_to_cutting_characters_if_one_item_per_list_is_too_much():
    data = [{"id": i, "text": "x" * 500} for i in range(10)]
    truncated = truncate_text(json.dumps(data), 300)
    assert len(truncated) <= 300
    assert truncated.startswith('[{"id": 0, "text": "xxx')


def test_truncate_text_cuts_deeply_nested_json_by_characters():
    # json.loads (in C) accepts deeper nesting than Python's recursion limit
    text = "[" * 3000 + "1" + "]" * 3000
    truncated = truncate_text(text, 100)
    assert len(truncated) <= 100


def test_truncate_json_keeps_text_that_looks_like_a_list():
    # The shortened list goes back where it was, whatever the other fields contain
    data = {"note": "[1, 2, 3]", "items": [{"id": i, "text": "[1, 2, 3]"} for i in range(200)]}
    parsed = json.loads(truncate_text(json.dumps(data), 1500))
    assert parsed["note"] == "[1, 2, 3]"
    assert parsed["items"][0] == data["items"][0]


def test_truncate_json_leaves_out_outer_items_before_shortening_their_lists():
    data = [{"id": i, "tags": [f"tag{k}" for k in range(10)]} for i in range(100)]
    text = json.dumps(data)
    parsed = json.loads(truncate_text(text, len(text) // 2))
    kept = [item for item in parsed if isinstance(item, dict)]
    assert 0 < len(kept) < 100
    assert all(item in data for item in kept)


def test_truncate_json_shortens_only_the_list_that_makes_it_too_large():
    data = {"tickets": [{"id": i, "body": "x" * 200} for i in range(300)], "assignees": [f"person {i}" for i in range(15)]}
    parsed = json.loads(truncate_text(json.dumps(data), 4000))
    assert parsed["assignees"] == data["assignees"]
    assert any(isinstance(item, str) and "items omitted" in item for item in parsed["tickets"])


def test_truncate_json_compacts_before_leaving_out_items():
    data = [{"id": i, "name": f"n{i}"} for i in range(60)]
    compact = json.dumps(data)
    truncated = truncate_text(json.dumps(data, indent=4), len(compact) + 10)
    assert truncated == compact


def test_measured_size_matches_serialized_size():
    data = {"a": [1, 2.5, None, True, 'ü "q"'], "b": {"c": [], "d": [{"e": "x"}, {}]}, "f": "…"}
    lists: list = []
    assert _measure(data, (), lists) == len(json.dumps(data, ensure_ascii=False))
    assert len(lists) == 2


def test_truncate_json_object_without_list_is_cut_as_text():
    data = {"text": "x" * 5000}
    truncated = truncate_text(json.dumps(data), 2000)
    assert "characters omitted" in truncated


def test_split_turns():
    messages = tool_turn(1, "x") + tool_turn(2, "y")
    turns = split_turns(messages)
    assert [turn[0].id for turn in turns] == ["h1", "h2"]
    assert sum(len(turn) for turn in turns) == len(messages)


def test_current_turn_tool_outputs_are_not_truncated():
    # Many parallel calls: the first results are far more than 10 messages from the end
    big = "x" * (OLD_TOOL_OUTPUT_MAX_LENGTH * 3)
    messages = tool_turn(1, big * 5) + tool_turn(2, big, calls=12)
    # Room for the current turn, but not for the old result as well
    selection = select_context(messages, len(big) * 14 // CHARS_PER_TOKEN)
    assert selection.dropped == []
    assert selection.kept == messages
    old_tool, *current_tools = [m for m in selection.model_messages if m.type == "tool"]
    assert len(old_tool.content) <= OLD_TOOL_OUTPUT_MAX_LENGTH
    assert "omitted" in old_tool.content
    assert all(m.content == big for m in current_tools)


def test_old_tool_outputs_are_not_truncated_while_the_conversation_fits():
    big = "x" * (OLD_TOOL_OUTPUT_MAX_LENGTH * 3)
    messages = tool_turn(1, big) + tool_turn(2, big) + [HumanMessage(content="latest", id="latest")]
    selection = select_context(messages, 100_000)
    assert selection.dropped == []
    assert selection.model_messages == messages


def test_old_tool_outputs_are_truncated_oldest_first():
    big = "x" * (MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN // 3)
    messages = tool_turn(1, big) + tool_turn(2, big) + tool_turn(3, big) + [HumanMessage(content="latest", id="latest")]
    # Room for two of the three results
    selection = select_context(messages, MIN_CONTEXT_BUDGET)
    assert selection.dropped == []
    assert selection.kept == messages
    oldest, *later = [m for m in selection.model_messages if m.type == "tool"]
    assert "omitted" in oldest.content
    assert all(m.content == big for m in later)
    assert sum(message_size(m) for m in selection.model_messages) <= MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN


def test_old_turns_are_dropped_whole_when_over_budget():
    budget = MIN_CONTEXT_BUDGET
    messages = []
    for n in range(30):
        messages += tool_turn(n, "y" * 1500)
    selection = select_context(messages, budget)
    assert selection.dropped
    assert selection.dropped + selection.kept == messages
    assert selection.kept[0].type == "human"
    # Trimmed below the budget, leaving room for the next turns
    assert sum(len(json.dumps(m.content)) for m in selection.model_messages) < budget * CHARS_PER_TOKEN
    # The current turn is always kept
    assert selection.kept[-len(tool_turn(0, "")):][0].id == "h29"


def test_remaining_turns_are_not_shortened_once_dropping_made_room():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    big = "y" * (OLD_TOOL_OUTPUT_MAX_LENGTH * 3 // 2)
    messages = []
    for n in range(6):
        messages += tool_turn(n, big)
    messages.append(HumanMessage(content="latest", id="latest"))
    # Even with all results shortened the conversation does not fit, so turns are dropped
    selection = select_context(messages, budget)
    assert selection.dropped
    remaining = [m for m in selection.model_messages if m.type == "tool"]
    assert len(remaining) > 1
    # Without the dropped turns the remaining ones fit in full
    assert all(m.content == big for m in remaining)
    assert selection.model_messages == selection.kept
    assert sum(message_size(m) for m in selection.model_messages) <= budget_chars
    # The next step, which starts from the turns kept in the state, sends them the same way
    following = select_context(selection.kept + [AIMessage(content="answer", id="answer")], budget)
    assert following.dropped == []
    assert following.model_messages[:len(selection.model_messages)] == selection.model_messages


def test_remaining_turns_are_shortened_oldest_first_if_they_still_do_not_fit():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    # Two of these fit into the budget only if one of them is shortened
    big = "y" * (budget_chars * 5 // 8)
    messages = []
    for n in range(6):
        messages += tool_turn(n, big)
    messages.append(HumanMessage(content="latest", id="latest"))
    selection = select_context(messages, budget)
    assert selection.dropped
    oldest, newest = [m for m in selection.model_messages if m.type == "tool"]
    assert "omitted" in oldest.content
    assert newest.content == big
    assert sum(message_size(m) for m in selection.model_messages) <= budget_chars
    following = select_context(selection.kept + [AIMessage(content="answer", id="answer")], budget)
    assert following.dropped == []
    assert following.model_messages[:len(selection.model_messages)] == selection.model_messages


def test_current_turn_alone_over_budget():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    huge = "z" * (budget_chars * 2)
    messages = [
        # Long enough that halving the two results alone does not make the turn fit
        HumanMessage(content="do it " + "d" * 1000, id="h"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "c1"}], id="a1"),
        ToolMessage(content=huge, name="lookup", tool_call_id="c1", id="t1"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "c2"}], id="a2"),
        ToolMessage(content=huge, name="lookup", tool_call_id="c2", id="t2"),
    ]
    selection = select_context(messages, budget)
    assert selection.dropped == []
    earlier, latest = [m for m in selection.model_messages if m.type == "tool"]
    # The result the model has not seen yet gets the most room, but no more than half the budget
    assert OLD_TOOL_OUTPUT_MAX_LENGTH < len(latest.content) <= budget_chars // 2 + 200
    assert len(earlier.content) <= OLD_TOOL_OUTPUT_MAX_LENGTH + 200
    # The state keeps the full results
    assert selection.kept == messages


def test_pending_tool_results_share_the_budget():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    big = "z" * budget_chars
    call_ids = [f"c{i}" for i in range(3)]
    messages = [
        HumanMessage(content="do it", id="h"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": cid} for cid in call_ids + ["small"]], id="a"),
        *[ToolMessage(content=big, name="lookup", tool_call_id=cid, id=f"t{cid}") for cid in call_ids],
        ToolMessage(content="tiny", name="lookup", tool_call_id="small", id="tsmall"),
    ]
    selection = select_context(messages, budget)
    *large, small = [m for m in selection.model_messages if m.type == "tool"]
    # Together the results fit, and the room the small one does not need goes to the large ones
    assert sum(len(json.dumps(m.content)) for m in selection.model_messages) <= budget_chars
    assert small.content == "tiny"
    assert all(len(m.content) > budget_chars // 4 for m in large)
    assert selection.kept == messages


def test_pending_tool_results_are_omitted_rather_than_exceeding_the_budget():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    # Escaped characters make the results larger than their text
    big = '"z"\n' * budget_chars
    call_ids = [f"c{i}" for i in range(12)]
    messages = [
        HumanMessage(content="do it", id="h"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": cid} for cid in call_ids], id="a"),
        *[ToolMessage(content=big, name="lookup", tool_call_id=cid, id=f"t{cid}") for cid in call_ids],
    ]
    selection = select_context(messages, budget)
    assert sum(message_size(m) for m in selection.model_messages) <= budget_chars
    tools = [m for m in selection.model_messages if m.type == "tool"]
    # Every tool call still has its result, the oldest ones without their content
    assert [m.tool_call_id for m in tools] == call_ids
    assert "result omitted" in tools[0].content
    assert "result omitted" not in tools[-1].content
    assert len(tools[-1].content) > OLD_TOOL_OUTPUT_MAX_LENGTH // 4
    assert selection.kept == messages


def test_earlier_tool_results_are_omitted_before_pending_ones():
    budget = MIN_CONTEXT_BUDGET
    budget_chars = budget * CHARS_PER_TOKEN
    big = "z" * budget_chars
    messages = [HumanMessage(content="do it", id="h")]
    for n in range(8):
        messages += [
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": f"c{n}"}], id=f"a{n}"),
            ToolMessage(content=big, name="lookup", tool_call_id=f"c{n}", id=f"t{n}"),
        ]
    selection = select_context(messages, budget)
    assert sum(message_size(m) for m in selection.model_messages) <= budget_chars
    tools = [m for m in selection.model_messages if m.type == "tool"]
    assert len(tools) == 8
    assert "result omitted" in tools[0].content
    assert "call lookup again" in tools[0].content
    # The result the model has not seen yet is still shown
    assert "result omitted" not in tools[-1].content
    assert len(tools[-1].content) > OLD_TOOL_OUTPUT_MAX_LENGTH // 2
    assert selection.kept == messages


def test_current_turn_marker_does_not_suggest_calling_again():
    budget = MIN_CONTEXT_BUDGET
    huge = "z" * (budget * CHARS_PER_TOKEN * 2)
    messages = tool_turn(1, huge) + tool_turn(2, huge)[:-1]
    selection = select_context(messages, budget)
    old, current = [m for m in selection.model_messages if m.type == "tool"]
    # Calling the tool again gets an old result back in full, but not one of the current turn
    assert "call lookup again" in old.content
    assert "call lookup again" not in current.content
    assert "too large to be shown in full" in current.content


def test_render_transcript():
    transcript = render_transcript(tool_turn(1, "result " * 1000), 100_000)
    assert "User: question 1" in transcript
    assert 'Assistant called the tool lookup with {"i": 0}' in transcript
    assert "Result of lookup:" in transcript
    assert "Assistant: answer 1" in transcript
    assert len(transcript) < 3000


def test_render_transcripts_keeps_turns_whole():
    messages = []
    for n in range(10):
        messages += tool_turn(n, "y" * 500)
    transcripts = render_transcripts(messages, 2000, 100)
    assert len(transcripts) > 1
    assert all(len(transcript) <= 2000 for transcript in transcripts)
    # Nothing is cut out, and no turn is split between two texts
    assert not any("omitted" in transcript for transcript in transcripts)
    assert all(transcript.startswith("User: question") and "Assistant: answer" in transcript.split("\n\n")[-1] for transcript in transcripts)
    assert "\n\n".join(transcripts) == render_transcript(messages, 100_000)
    # Beyond the limit, the oldest turns are left out
    latest = render_transcripts(messages, 2000, 2)
    assert latest == transcripts[-2:]
    # A turn that is too long on its own is still cut
    assert "omitted" in render_transcripts(tool_turn(0, "y" * 500), 300, 100)[0]


def test_graph_replaces_dropped_messages_and_keeps_summary():
    """The update call_model returns once it has summarized the dropped turns"""
    # Without the final answer, which call_model is about to give
    messages = (tool_turn(1, "a") + tool_turn(2, "b"))[:-1]
    kept = tool_turn(2, "b")[:-1]

    async def call_model(state, config):
        if len(state["messages"]) == len(messages):
            return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept, AIMessage(content="done")], "summary": "earlier: 1"}
        return {"messages": [AIMessage(content="again")]}

    async def run():
        checkpointer = MemorySaver(serde=JsonPlusSerializer())
        graph, _ = await get_graph(call_model, [], checkpointer)
        config = {"configurable": {"thread_id": "t"}}
        await graph.ainvoke({"messages": messages}, config)
        state = graph.get_state(config).values
        assert state["summary"] == "earlier: 1"
        assert [m.id for m in state["messages"][:-1]] == [m.id for m in kept]
        assert state["messages"][-1].content == "done"
        # The summary stays when later steps do not touch it
        await graph.ainvoke({"messages": [HumanMessage(content="more")]}, config)
        assert graph.get_state(config).values["summary"] == "earlier: 1"

    asyncio.run(run())


def test_react_summarizes_dropped_turns_without_streaming_the_summary():
    from ex_app.lib import agent
    from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy
    from ex_app.lib.nc_model import ChatWithNextcloud, Task, extract_text_content

    scheduled = []

    async def get_tools(nc):
        return []

    async def get_confirmation_policy(nc):
        return ConfirmationPolicy()

    async def get_context_budget(nc):
        return MIN_CONTEXT_BUDGET

    async def user_timezone_async(nc):
        return None

    async def schedule_task(self, task_input, prefer_streaming=False):
        scheduled.append(task_input)
        if task_input["system_prompt"].startswith("You summarize"):
            output = "SUMMARY-TEXT"
        else:
            output = "final answer"
        return Task(id=len(scheduled), status="STATUS_SUCCESSFUL", output={"output": output})

    async def answer(state, config):
        return {"messages": [AIMessage(content="ok " + "w" * 1500)]}

    async def build_token():
        checkpointer = MemorySaver(serde=JsonPlusSerializer())
        graph, _ = await get_graph(answer, [], checkpointer)
        config = {"configurable": {"thread_id": "thread-1"}}
        # More than the budget, but the dropped turns still fit into one request to the summarizer
        for n in range(3):
            await graph.ainvoke({"messages": [HumanMessage(content=f"question {n} " + "q" * 1500)]}, config)
        return agent.export_conversation(checkpointer)

    streamed = []

    async def stream_output(state):
        streamed.append(state["output"])

    patches = [
        (agent, "get_tools", get_tools),
        (agent, "get_confirmation_policy", get_confirmation_policy),
        (agent, "get_context_budget", get_context_budget),
        (agent, "user_timezone_async", user_timezone_async),
        (ChatWithNextcloud, "_schedule_task", schedule_task),
    ]
    originals = [(obj, name, getattr(obj, name)) for obj, name, _ in patches]
    for obj, name, value in patches:
        setattr(obj, name, value)
    try:
        token = asyncio.run(build_token())
        task = {
            "type": "core:contextagent:interaction",
            "preferStreaming": True,
            "input": {"input": "latest question", "confirmation": 1, "conversation_token": token},
        }
        result = asyncio.run(agent.react(task, AsyncNextcloudApp(), stream_output))
    finally:
        for obj, name, value in originals:
            setattr(obj, name, value)

    summary_calls = [t for t in scheduled if t["system_prompt"].startswith("You summarize")]
    model_calls = [t for t in scheduled if t not in summary_calls]
    assert len(summary_calls) == 1
    assert "question 0" in summary_calls[0]["input"]
    assert len(model_calls) == 1
    # The summary leads the history and is kept out of the instructions
    assert "SUMMARY-TEXT" not in model_calls[0]["system_prompt"]
    leading = json.loads(model_calls[0]["history"][0])
    assert leading["role"] == "human"
    assert leading["content"] == agent.SUMMARY_MESSAGE_PREFIX + "SUMMARY-TEXT"
    assert not any("SUMMARY-TEXT" in entry for entry in model_calls[0]["history"][1:])
    assert model_calls[0]["input"] == "latest question"
    assert len(model_calls[0]["history"]) < 40
    assert result["output"] == "final answer"
    assert not any("SUMMARY-TEXT" in output for output in streamed)

    async def load_state():
        graph, _ = await get_graph(answer, [], agent.load_conversation(result["conversation_token"]))
        return graph.get_state({"configurable": {"thread_id": "thread-1"}}).values

    state = asyncio.run(load_state())
    assert state["summary"] == "SUMMARY-TEXT"
    assert state["messages"][0].type == "human"
    # The summary message is not kept in the state: the history without it, the latest question and the answer
    assert not any("SUMMARY-TEXT" in extract_text_content(m.content) for m in state["messages"])
    assert len(state["messages"]) == len(model_calls[0]["history"]) - 1 + 2


def test_react_summarizes_a_long_conversation_in_steps():
    from ex_app.lib import agent
    from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy
    from ex_app.lib.nc_model import ChatWithNextcloud, Task

    scheduled = []

    async def get_tools(nc):
        return []

    async def get_confirmation_policy(nc):
        return ConfirmationPolicy()

    async def get_context_budget(nc):
        return MIN_CONTEXT_BUDGET

    async def user_timezone_async(nc):
        return None

    async def schedule_task(self, task_input, prefer_streaming=False):
        scheduled.append(task_input)
        if task_input["system_prompt"].startswith("You summarize"):
            output = f"SUMMARY-{len(scheduled)}"
        else:
            output = "final answer"
        return Task(id=len(scheduled), status="STATUS_SUCCESSFUL", output={"output": output})

    async def answer(state, config):
        return {"messages": [AIMessage(content="ok " + "w" * 1500)]}

    async def build_token():
        checkpointer = MemorySaver(serde=JsonPlusSerializer())
        graph, _ = await get_graph(answer, [], checkpointer)
        config = {"configurable": {"thread_id": "thread-1"}}
        # Many times the budget, as in a conversation from before conversations were summarized
        for n in range(20):
            await graph.ainvoke({"messages": [HumanMessage(content=f"question {n} " + "q" * 1500)]}, config)
        return agent.export_conversation(checkpointer)

    patches = [
        (agent, "get_tools", get_tools),
        (agent, "get_confirmation_policy", get_confirmation_policy),
        (agent, "get_context_budget", get_context_budget),
        (agent, "user_timezone_async", user_timezone_async),
        (ChatWithNextcloud, "_schedule_task", schedule_task),
    ]
    originals = [(obj, name, getattr(obj, name)) for obj, name, _ in patches]
    for obj, name, value in patches:
        setattr(obj, name, value)
    try:
        token = asyncio.run(build_token())
        task = {
            "type": "core:contextagent:interaction",
            "input": {"input": "latest question", "confirmation": 1, "conversation_token": token},
        }
        result = asyncio.run(agent.react(task, AsyncNextcloudApp()))
    finally:
        for obj, name, value in originals:
            setattr(obj, name, value)

    summary_calls = [t for t in scheduled if t["system_prompt"].startswith("You summarize")]
    model_calls = [t for t in scheduled if t not in summary_calls]
    assert len(summary_calls) == agent.SUMMARY_MAX_STEPS
    assert len(model_calls) == 1
    inputs = [t["input"] for t in summary_calls]
    # Each request fits, and no turn was cut to make it fit
    assert all(len(text) <= MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN for text in inputs)
    assert not any("omitted" in text for text in inputs)
    # Each step folds the next turns into the summary of the step before
    assert "Summary of the conversation so far" not in inputs[0]
    for n, text in enumerate(inputs[1:], start=1):
        assert text.startswith(f"Summary of the conversation so far:\n\nSUMMARY-{n}\n\n")
    # The dropped turns are summarized in order up to the first one that is kept, only the oldest are left out
    asked = [int(line.split()[2]) for text in inputs for line in text.split("\n\n") if line.startswith("User: question ")]
    kept = json.loads(model_calls[0]["history"][1])["content"]
    assert asked == list(range(asked[0], asked[-1] + 1))
    assert asked[0] > 0
    assert kept.startswith(f"question {asked[-1] + 1} ")
    # The request to the model gets the summary of the last step
    assert json.loads(model_calls[0]["history"][0])["content"] == agent.SUMMARY_MESSAGE_PREFIX + f"SUMMARY-{agent.SUMMARY_MAX_STEPS}"
    assert result["output"] == "final answer"


def test_reserved_size_comes_off_the_budget():
    budget = 3 * MIN_CONTEXT_BUDGET
    messages = []
    for n in range(12):
        messages += tool_turn(n, "x" * 1500)
    messages.append(HumanMessage(content="latest", id="latest"))
    assert not select_context(messages, budget).dropped

    reserved = MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN
    selection = select_context(messages, budget, reserved)
    assert selection.dropped
    assert sum(message_size(m) for m in selection.model_messages) + reserved <= budget * CHARS_PER_TOKEN


def test_conversation_keeps_a_minimum_when_the_rest_takes_up_the_budget():
    budget = 3 * MIN_CONTEXT_BUDGET
    messages = tool_turn(0, "x" * 1500) + [HumanMessage(content="latest", id="latest")]
    selection = select_context(messages, budget, 10 * budget * CHARS_PER_TOKEN)
    assert not selection.dropped
    assert selection.model_messages == messages


def test_react_counts_instructions_and_tools_towards_the_budget():
    from langchain_core.tools import tool

    from ex_app.lib import agent
    from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy
    from ex_app.lib.nc_model import ChatWithNextcloud, Task

    budget = 4 * MIN_CONTEXT_BUDGET
    scheduled = []
    logged = []

    @tool
    def big_tool() -> str:
        """Placeholder"""
        return ""

    # As large as half the budget
    big_tool.description = "d" * (2 * MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN)

    async def get_confirmation_policy(nc):
        return ConfirmationPolicy()

    async def get_context_budget(nc):
        return budget

    async def user_timezone_async(nc):
        return None

    async def log(nc, level, content):
        logged.append(str(content))

    async def schedule_task(self, task_input, prefer_streaming=False):
        scheduled.append(task_input)
        # The summarizer ignores the length it is asked for
        output = "S" * (budget * CHARS_PER_TOKEN) if task_input["system_prompt"].startswith("You summarize") else "final answer"
        return Task(id=len(scheduled), status="STATUS_SUCCESSFUL", output={"output": output})

    async def answer(state, config):
        return {"messages": [AIMessage(content="ok " + "w" * 1500)]}

    async def build_token():
        checkpointer = MemorySaver(serde=JsonPlusSerializer())
        graph, _ = await get_graph(answer, [], checkpointer)
        config = {"configurable": {"thread_id": "thread-1"}}
        # About half of the budget, so it fits unless the tools are counted
        for n in range(5):
            await graph.ainvoke({"messages": [HumanMessage(content=f"question {n} " + "q" * 1500)]}, config)
        return agent.export_conversation(checkpointer)

    def run(tools):
        scheduled.clear()
        logged.clear()

        async def get_tools(nc):
            return tools

        patches = [
            (agent, "get_tools", get_tools),
            (agent, "get_confirmation_policy", get_confirmation_policy),
            (agent, "get_context_budget", get_context_budget),
            (agent, "user_timezone_async", user_timezone_async),
            (agent, "log", log),
            (ChatWithNextcloud, "_schedule_task", schedule_task),
        ]
        originals = [(obj, name, getattr(obj, name)) for obj, name, _ in patches]
        for obj, name, value in patches:
            setattr(obj, name, value)
        try:
            token = asyncio.run(build_token())
            task = {
                "type": "core:contextagent:interaction",
                "input": {"input": "latest question", "confirmation": 1, "conversation_token": token},
            }
            asyncio.run(agent.react(task, AsyncNextcloudApp()))
        finally:
            for obj, name, value in originals:
                setattr(obj, name, value)
        return [t for t in scheduled if t["system_prompt"].startswith("You summarize")]

    assert not run([])
    assert not any("context budget" in line for line in logged)

    assert len(run([big_tool])) == 1
    request = scheduled[-1]
    # The new summary is sent along and counts as well
    assert json.loads(request["history"][0])["content"].startswith(agent.SUMMARY_MESSAGE_PREFIX + "S")
    size = len(request["system_prompt"]) + len(request["tools"]) + sum(len(entry) for entry in request["history"]) + len(request["input"])
    assert size <= budget * CHARS_PER_TOKEN
    assert not any("context budget" in line for line in logged)

    # Tools that leave less than the minimum for the conversation are reported
    big_tool.description = "d" * (3 * MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN)
    run([big_tool])
    assert any("context budget" in line for line in logged)


def test_shortening_a_large_json_result_is_fast():
    # a tool result of about 5 MB: a list of 20,000 tickets with nested fields
    items = [{"id": i, "title": f"Ticket {i}", "tags": ["sync", "client"], "text": "word " * 40} for i in range(20000)]
    text = json.dumps({"tickets": items, "count": len(items)})
    assert len(text) > 5_000_000
    start = time.perf_counter()
    result = truncate_text(text, 20000, "list_tickets")
    # about 0.1 s on a laptop; the generous limit only catches quadratic work, not a slow runner
    assert time.perf_counter() - start < 5
    assert len(result) <= 20000
    json.loads(result)


def test_capped_json_is_replayed_from_the_original_when_the_budget_grows():
    output = json.dumps({"tickets": [{"id": i} for i in range(1200)]})
    messages = tool_turn(1, output)
    first = select_context(messages[:-1], 8000, reserved_chars=12000, recall_sources={"lookup"})
    assert first.tool_result_caps == {"tc1-0": 10000}
    assert json.loads(first.model_messages[2].content)["tickets"][-1] == {"id": 1199}
    follow = messages + [HumanMessage(content="follow up")]
    again = select_context(follow, 8000, previous_caps=first.tool_result_caps)
    assert again.model_messages[:3] == first.model_messages
    assert again.kept[2].content == output
    # A conversation without recorded caps still uses the original policy.
    assert select_context(follow, 8000).model_messages == follow


def test_replay_does_not_override_pressure_or_keep_caps_for_dropped_messages():
    messages = tool_turn(1, "x" * 24000)
    first = select_context(messages[:-1], 8000, recall_sources={"lookup"})
    follow = messages + [HumanMessage(content="follow up")]
    tight = select_context(follow, MIN_CONTEXT_BUDGET, previous_caps=first.tool_result_caps)
    # Same cut as upstream, with the non-refetch marker for historical results.
    assert tight.model_messages[2].content == truncate_text(messages[2].content, OLD_TOOL_OUTPUT_MAX_LENGTH, "lookup", False)
    assert message_size(tight.model_messages[2]) <= OLD_TOOL_OUTPUT_MAX_LENGTH
    long_history = messages + [HumanMessage(content="z" * 7500)]
    trimmed = select_context(long_history, MIN_CONTEXT_BUDGET, previous_caps=first.tool_result_caps)
    assert trimmed.dropped == messages
    assert not trimmed.tool_result_caps
    assert first.tool_result_caps == {"tc1-0": 16000}


def test_replay_uses_message_ids_and_keeps_parallel_tool_results_separate():
    messages = tool_turn(1, "small", calls=2)
    messages[2].content = "x" * 20000
    first = select_context(messages[:-1], 8000, recall_sources={"lookup"})
    assert first.tool_result_caps == {"tc1-0": 16000}
    other = tool_turn(2, "y" * 18000)
    other[2].tool_call_id = messages[2].tool_call_id
    other[1].tool_calls[0]["id"] = messages[2].tool_call_id
    again = select_context(messages + other, 12000, previous_caps=first.tool_result_caps)
    assert again.model_messages[:4] == first.model_messages
    assert again.model_messages[-2] == other[2]


def test_react_replays_capped_result_after_conversation_reload(monkeypatch):
    from unittest.mock import AsyncMock

    from langchain_core.tools import tool

    from ex_app.lib import agent
    from ex_app.lib.all_tools.lib.impulse import ConfirmationPolicy, always_allow
    from ex_app.lib.nc_model import ChatWithNextcloud, Task

    monkeypatch.setenv("CONTEXT_AGENT_RECALL_TOOLS", "lookup")
    scheduled = []
    reads = []

    class TestClient(AsyncNextcloudApp):
        @property
        async def user(self):
            return "tester"

    @tool
    @always_allow
    def lookup() -> str:
        """Fetch a synthetic report."""
        reads.append(True)
        return "report " * 8400 + "\nRecord 42: secret code DE73\n" + "report " * 5600

    async def schedule(self, task_input, prefer_streaming=False):
        scheduled.append(task_input)
        output = {"output": "answer"}
        if len(scheduled) == 1:
            output = {"output": "", "tool_calls": [{"name": "lookup", "args": {}, "id": "c1"}]}
        if len(scheduled) == 3:
            output = {"output": "", "tool_calls": [
                {"name": "recall_tool_result", "args": {"query": "Record 42"}, "id": "c2"}
            ]}
        return Task(id=len(scheduled), status="STATUS_SUCCESSFUL", output=output)

    monkeypatch.setattr(agent, "get_tools", AsyncMock(return_value=[lookup]))
    monkeypatch.setattr(agent, "get_confirmation_policy", AsyncMock(return_value=ConfirmationPolicy()))
    monkeypatch.setattr(agent, "get_context_budget", AsyncMock(return_value=40000))
    monkeypatch.setattr(agent, "user_timezone_async", AsyncMock(return_value=None))
    monkeypatch.setattr(ChatWithNextcloud, "_schedule_task", schedule)

    def ask(question, token, client=TestClient):
        task = {
            "type": "core:contextagent:interaction",
            "input": {"input": question, "confirmation": 1, "conversation_token": token},
        }
        return asyncio.run(agent.react(task, client()))["conversation_token"]

    token = ask("fetch", "")
    ask("Which code belongs to the hidden record?", token)
    assert len(scheduled) == 4
    sent = json.loads(scheduled[1]["tool_message"])[0]
    assert "too large" in sent["content"]
    history = [json.loads(row) for row in scheduled[2]["history"]]
    assert history[2] == {"role": "tool", **sent}

    assert "DE73" not in sent["content"]
    assert len(reads) == 1
    assert scheduled[3]["history"][:len(history)] == scheduled[2]["history"]
    assert len({s["tools"] for s in scheduled}) == len({s["system_prompt"] for s in scheduled}) == 1
    assert "DE73" in json.loads(scheduled[3]["tool_message"])[0]["content"]
    schema = json.loads(scheduled[0]["tools"])[-1]["function"]["parameters"]
    assert set(schema["properties"]) == {"query", "source", "occurrence"}

    # Branch from the same token. Explicit references require no model round trip.
    branch = ask("Please quote Record 42.", token)
    assert len(scheduled) == 5
    assert "DE73" in json.loads(scheduled[-1]["tool_message"])[0]["content"]
    assert [json.loads(row) for row in scheduled[-1]["history"]][:4] == history[:4]
    # The previous excerpt is still visible after reloading the conversation.
    ask("Please quote Record 42 again.", branch)
    assert not scheduled[-1]["tool_message"]
    assert scheduled[-1]["history"][:len(scheduled[-2]["history"])] == scheduled[-2]["history"]
    assert "DE73" in json.loads(scheduled[-1]["history"][-2])["content"]
    assert len(reads) == 1

    class OtherClient(TestClient):
        @property
        async def user(self):
            return "other"

    import pytest
    with pytest.raises(ValueError, match="different user"):
        ask("Record 42", token, OtherClient)
    assert len(scheduled) == 6

    # No lookup when the extra exchange itself would exceed the remaining space.
    available = 40000 * CHARS_PER_TOKEN - len(scheduled[2]["system_prompt"]) - len(scheduled[2]["tools"])
    for msg in history:
        available -= len(json.dumps(msg["content"], ensure_ascii=False))
        if msg.get("tool_calls"):
            available -= len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    ask("Record 42 " + "x" * (available - 70), token)
    assert json.loads(scheduled[-1]["history"][2]) == history[2]
    assert not scheduled[-1]["tool_message"]
    monkeypatch.delenv("CONTEXT_AGENT_RECALL_TOOLS")
    ask("Record 42", token)
    assert not scheduled[-1]["tool_message"]
    assert "recall_tool_result" not in scheduled[-1]["tools"]
    assert "DE73" in json.loads(scheduled[-1]["history"][2])["content"]


def test_recall_sizing_uses_already_shown_results_before_compacting():
    messages = tool_turn(1, "".join(f"Case {i} | submitted for processing\n" for i in range(500)))
    first = select_context(messages[:-1], MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    next_turn = messages + [HumanMessage(content="follow up")]
    replay = select_context(next_turn, MIN_CONTEXT_BUDGET, previous_caps=first.tool_result_caps)
    assert replay.model_messages[:3] == first.model_messages
    assert replay.kept == next_turn
    assert sum(map(message_size, replay.model_messages)) <= MIN_CONTEXT_BUDGET * CHARS_PER_TOKEN


def test_recall_only_searches_retained_successful_results_of_enabled_tools():
    from ex_app.lib.result_recall import recall_result

    original = tool_turn(1, "A-100: one")[2]
    state = {"messages": [original], "tool_result_caps": {}}
    assert "error" in recall_result(state, {"lookup"}, "A-100")
    state["tool_result_caps"][original.id] = 4000
    assert "error" in recall_result(state, set(), "A-100")
    assert "error" in recall_result(state, {"lookup"}, "A-100", source="other")
    assert "error" in recall_result(state, {"lookup"}, "A-10")
    assert "error" in recall_result(state, {"lookup"}, ".*")
    assert "error" in recall_result(state, {"lookup"}, "")
    assert "error" in recall_result(state, {"lookup"}, "A-100", occurrence=0)
    assert recall_result(state, {"lookup"}, "a-100")["excerpt"] == original.content
    original.status = "error"
    assert "error" in recall_result(state, {"lookup"}, "A-100")


def test_recall_does_not_guess_ambiguous_matches_or_repeat_ids():
    from ex_app.lib.result_recall import recall_references, recall_result

    first = tool_turn(1, "Ticket 12: a\nAuftrag #42: fertig")[2]
    last = tool_turn(2, "Ticket 12: b\nINC-123: pending")[2]
    state = {"messages": [first, last], "tool_result_caps": {first.id: 4000, last.id: 4000}}
    assert not recall_references(state, {"lookup"}, "Ticket 12")
    assert recall_result(state, {"lookup"}, "Ticket 12", occurrence=2)["excerpt"] == "Ticket 12: a"
    messages = recall_references(state, {"lookup"}, "Auftrag #42, INC-123, inc-123?")
    assert len(messages) == 3
    assert [json.loads(m.content)["excerpt"] for m in messages[1:]] == ["Auftrag #42: fertig", "INC-123: pending"]
    assert [m.tool_call_id for m in messages[1:]] == [c["id"] for c in messages[0].tool_calls]


def test_recall_bounds_excerpts_in_long_lines_and_limits_automatic_work():
    from ex_app.lib.result_recall import MAX_EXCERPT, recall_references, recall_result

    raw = json.dumps({"items": [f"Ticket {i}" for i in range(3000)]})
    msg = tool_turn(1, raw)[2]
    state = {"messages": [msg], "tool_result_caps": {msg.id: 4000}}
    result = recall_result(state, {"lookup"}, "Ticket 1598")
    assert result["offset"] == raw.index("Ticket 1598")
    assert "Ticket 1598" in result["excerpt"]
    assert len(result["excerpt"]) <= MAX_EXCERPT
    # Adjacent IDs share the first excerpt. Spaced IDs still exercise the four-call limit.
    assert len(recall_references(state, {"lookup"}, ", ".join(f"Ticket {i}" for i in range(10)))) == 2
    assert len(recall_references(state, {"lookup"}, ", ".join(f"Ticket {i * 100}" for i in range(10)))) == 5


def test_record_preview_is_opt_in_and_preserves_the_raw_result():
    raw = "".join(f"Order {i:04} | confirmed for Tuesday\n" for i in range(500))
    history = tool_turn(1, raw)[:-1]
    normal = select_context(history, MIN_CONTEXT_BUDGET)
    assert select_context(history, MIN_CONTEXT_BUDGET, recall_sources={"other"}) == normal
    assert not normal.tool_result_caps
    limited = select_context(history, MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert limited.tool_result_caps == {"tc1-0": OLD_TOOL_OUTPUT_MAX_LENGTH}
    assert limited.kept == history
    assert limited.kept[2].content == raw
    assert message_size(limited.model_messages[2]) <= OLD_TOOL_OUTPUT_MAX_LENGTH
    assert len(normal.model_messages[2].content) > OLD_TOOL_OUTPUT_MAX_LENGTH


def test_record_preview_leaves_oversized_prose_and_repeated_headers_alone():
    from ex_app.lib.result_recall import numbered_rows

    assert numbered_rows("Header\n" + "".join(f"Report 3 | Parcel {i}: next\n" for i in range(4)))
    for raw in ("long paragraph " * 1000, "Report 14 | repeated heading\n" * 500):
        assert not numbered_rows(raw)
        history = tool_turn(1, raw)[:-1]
        assert select_context(history, MIN_CONTEXT_BUDGET, recall_sources={"lookup"}) == select_context(history, MIN_CONTEXT_BUDGET)


def test_preview_keeps_the_regular_view_when_it_contains_an_extra_label():
    raw = "".join(f"Item {i:03} | status approved for delivery\n" for i in range(350))
    raw = raw.replace("Item 050 | status approved", "Item 050 | status rejected")
    history = tool_turn(1, raw)[:-1]
    regular = select_context(history, MIN_CONTEXT_BUDGET)
    assert "rejected" in regular.model_messages[2].content
    guarded = select_context(history, MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert guarded.model_messages == regular.model_messages
    assert guarded.tool_result_caps == {"tc1-0": 4000}


def test_first_read_can_supply_a_missing_record_without_replaying_old_results():
    from ex_app.lib.result_recall import recall_for_turn

    raw = "".join(f"Order {i:04} | confirmed for Tuesday\n" for i in range(500))
    old, new = tool_turn(1, raw), tool_turn(2, raw)[:-1]
    new[0].content = "Please quote Order 0321"
    selected = select_context(new, MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert "0321" not in selected.model_messages[2].content
    caps = {**selected.tool_result_caps, old[2].id: 2000}
    extra = recall_for_turn(old + new, caps, {"lookup"})
    assert len(extra) == 2
    assert "Order 0321" in json.loads(extra[1].content)["excerpt"]
    assert not recall_for_turn(old + new + extra, caps, {"lookup"})
    assert not recall_for_turn(old + new + extra + [new[0]], caps, {"lookup"})


def test_keyword_lookup_requires_a_single_unambiguous_row():
    from ex_app.lib.result_recall import recall_for_turn

    raw = "".join(f"Order {i:04} | approved for Tuesday\n" for i in range(500))
    raw = raw.replace("0300 | approved", "0300 | rejected").replace("0301 | approved", "0301 | delayed")
    messages = tool_turn(1, raw)
    caps = {"tc1-0": 2000}

    def search(text):
        return recall_for_turn(messages + [HumanMessage(content=text)], caps, {"lookup"})

    assert "Order 0300" in search("Which was rejected?")[1].content
    assert not search("Which was approved?")
    assert not search("Which was rejected or delayed?")
    assert not search("Check Order 9999, which was rejected.")


def test_strong_preview_rejects_numeric_outliers_and_missing_rows():
    from ex_app.lib.result_recall import uniform_series

    raw = "".join(f"Parcel {i:04} | Quantity 100 | in shipment\n" for i in range(380))
    assert uniform_series(raw)
    assert uniform_series(raw[:-9])
    assert not uniform_series(raw.replace("Parcel 0200", "Parcel 0201"))
    abnormal = raw.replace("0040 | Quantity 100", "0040 | Quantity 999")
    assert not uniform_series(abnormal)
    history = tool_turn(1, abnormal)[:-1]
    guarded = select_context(history, MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert "Quantity 999" in guarded.model_messages[2].content
    assert guarded.model_messages == select_context(history, MIN_CONTEXT_BUDGET).model_messages


def test_variable_records_shrink_once_as_history_but_remain_searchable():
    from ex_app.lib.result_recall import recall_for_turn

    raw = "".join(f"Parcel {i:04} | Quantity {i*17} | in shipment\n" for i in range(380))
    messages = tool_turn(1, raw)
    first = select_context(messages[:-1], MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert first.tool_result_caps == {"tc1-0": 4000}
    follow = messages + [HumanMessage(content="Find Parcel 0200")]
    second = select_context(follow, MIN_CONTEXT_BUDGET, previous_caps=first.tool_result_caps)
    assert first.tool_result_caps == {"tc1-0": 4000}
    assert second.tool_result_caps == {"tc1-0": OLD_TOOL_OUTPUT_MAX_LENGTH}
    extra = recall_for_turn(second.kept, second.tool_result_caps, {"lookup"})
    assert "Quantity 3400" in extra[1].content
    later = select_context(follow + extra, 32000, previous_caps=second.tool_result_caps)
    assert later.model_messages[:len(follow)] == second.model_messages
    assert later.kept[2].content == raw


def test_recall_skips_visible_rows_and_rechecks_after_a_preview_shrinks():
    from ex_app.lib.result_recall import recall_for_turn

    report = "name: delivery-report-268\n" + "".join(f"Item {i:03} | code {i:08X} | approved\n" for i in range(1, 241))
    turn = tool_turn(1, report)
    turn[0].content = "Read delivery-report-268. Quote Item 001 and Item 240."
    first = select_context(turn[:-1], MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert first.tool_result_caps and "Item 060" in first.model_messages[2].content
    assert not recall_for_turn(first.kept, first.tool_result_caps, {"lookup"}, first.model_messages)

    follow = turn + [HumanMessage(content="Quote Item 001, Item 060 and Item 240.")]
    second = select_context(follow, MIN_CONTEXT_BUDGET, previous_caps=first.tool_result_caps)
    assert "Item 060" not in second.model_messages[2].content
    extra = recall_for_turn(second.kept, second.tool_result_caps, {"lookup"}, second.model_messages)
    assert len(extra) == 2
    assert "Item 060" in extra[1].content


def test_recall_distinguishes_compound_names_from_record_ids():
    from ex_app.lib.result_recall import recall_for_turn

    turn = tool_turn(1, "name: delivery-report-268\nINC-123: approved\n")
    caps = {turn[2].id: 10}
    assert not recall_for_turn(turn + [HumanMessage(content="Read delivery-report-268")], caps, {"lookup"})
    question = "Read delivery-report-268 and check INC-123"
    result = recall_for_turn(turn + [HumanMessage(content=question)], caps, {"lookup"})
    assert len(result) == 2 and "INC-123" in result[1].content


def test_recall_deduplicates_a_row_only_while_the_full_excerpt_is_visible():
    from ex_app.lib.result_recall import recall_for_turn

    turn = tool_turn(1, "Order 42 | Ticket 19 | approved\n")
    caps = {turn[2].id: 10}
    question = HumanMessage(content="Order 42 and Ticket 19")
    messages = turn + [question]
    partial = turn[2].model_copy(update={"content": "Order 42 | …"})
    extra = recall_for_turn(messages, caps, {"lookup"}, [partial])
    assert len(extra) == 2 and "approved" in extra[1].content
    follow = messages + extra + [AIMessage(content="ok"), question]
    assert not recall_for_turn(follow, caps, {"lookup"}, [partial, *extra])
    assert len(recall_for_turn(follow, caps, {"lookup"}, [partial])) == 2
    cut = extra[1].model_copy(update={"content": extra[1].content[:20] + "…"})
    assert len(recall_for_turn(follow, caps, {"lookup"}, [partial, cut])) == 2
    assert len(recall_for_turn(messages, caps, {"lookup"}, [turn[2].model_copy(update={"name": "other"})])) == 2


def test_recall_skips_visible_keyword_hits():
    from ex_app.lib.result_recall import recall_for_turn

    raw = "".join(f"Order {i:04} | approved\n" for i in range(500)).replace("0001 | approved", "0001 | rejected")
    turn = tool_turn(1, raw)[:-1]
    turn[0].content = "Which was rejected?"
    view = select_context(turn, MIN_CONTEXT_BUDGET, recall_sources={"lookup"})
    assert view.tool_result_caps and "rejected" in view.model_messages[2].content
    assert not recall_for_turn(view.kept, view.tool_result_caps, {"lookup"}, view.model_messages)
