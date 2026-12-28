# SPDX-FileCopyrightText: 2026 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Deck move tool must read back the actual destination stack."""

import asyncio
import json
from types import SimpleNamespace

from ex_app.lib.all_tools import deck


class FakeResponse:
    status_code = 200
    reason_phrase = "OK"

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class FakeAdapter:
    def __init__(self, moved=True):
        self.moved = moved
        self.card = {"id": 10, "stackId": 2}
        self.requests = []

    async def request(self, method, url, headers=None, json=None):
        self.requests.append((method, url, json))
        if method == "GET" and url.endswith("/boards/1/stacks"):
            return FakeResponse([{"id": 2}, {"id": 3}])
        if method == "PUT" and url.endswith("/boards/1/stacks/3/cards/10/reorder"):
            assert json == {"stackId": 3, "order": 999}
            if self.moved:
                self.card["stackId"] = 3
            return FakeResponse([dict(self.card)])
        if method == "GET" and url.endswith("/boards/1/stacks/3/cards/10"):
            # Deck resolves by card id even if the stack in the URL is wrong.
            return FakeResponse(dict(self.card))
        raise AssertionError(f"unexpected request {method} {url}")


def call_move(moved=True):
    adapter = FakeAdapter(moved=moved)
    nc = SimpleNamespace(
        app_cfg=SimpleNamespace(endpoint="https://nc.test"),
        _session=SimpleNamespace(adapter=adapter),
    )
    async def run():
        tools = {tool.name: tool for tool in await deck.get_tools(nc)}
        return await tools["move_card"].coroutine(
            board_id=1, stack_id=2, card_id=10, target_stack_id=3,
        )
    try:
        result = asyncio.run(run())
    except ValueError as exc:
        result = exc
    return result, adapter


def test_move_uses_destination_scoped_route_and_verifies_target():
    result, adapter = call_move()
    assert json.loads(result)[0]["stackId"] == 3
    assert adapter.requests[1] == (
        "PUT", "https://nc.test/index.php/apps/deck/api/v1.0/boards/1/stacks/3/cards/10/reorder",
        {"stackId": 3, "order": 999},
    )
    assert adapter.requests[2][0] == "GET"
    assert adapter.requests[2][1].endswith("/boards/1/stacks/3/cards/10")


def test_false_success_is_visible_failure():
    result, adapter = call_move(moved=False)
    assert isinstance(result, ValueError)
    assert "did not move card 10 to stack 3" in str(result)
    assert adapter.card["stackId"] == 2
