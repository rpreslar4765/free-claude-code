"""Exact Anthropic counts are best effort and never disturb Messages traffic."""

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from free_claude_code.core.anthropic.passthrough import NativeMessagesRequest
from free_claude_code.core.history_replay import (
    HistoryMode,
    ReplayOrigin,
    ReplayRecord,
    encode_replay,
    is_replay,
)
from free_claude_code.core.json_types import JsonObject
from free_claude_code.providers.anthropic.provider import MAX_CONCURRENT_TOKEN_COUNTS
from free_claude_code.providers.history_negotiation import HistoryModeCache
from tests.providers.test_anthropic_provider import provider

BODY = {
    "model": "claude-test",
    "messages": [{"role": "user", "content": [{"type": "future", "keep": [1]}]}],
    "system": "be brief",
    "tools": [{"type": "web_search_future", "name": "web_search"}],
    "betas": ["body-beta"],
}


@pytest.mark.asyncio
async def test_count_uses_provider_credentials_and_preserves_native_body():
    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={"input_tokens": 1234})

    p = provider(handle)
    try:
        tokens = await p.count_message_tokens(
            BODY,
            request_headers={
                "authorization": "Bearer proxy-token",
                "x-api-key": "proxy-token",
                "cookie": "session=1",
                "anthropic-beta": "header-beta",
            },
        )
    finally:
        await p.cleanup()

    assert tokens == 1234
    (request,) = sent
    assert str(request.url) == "https://api.anthropic.com/v1/messages/count_tokens"
    assert request.headers["authorization"] == "Bearer upstream-secret"
    assert request.headers["anthropic-workspace-id"] == "wrkspc_test"
    assert request.headers["anthropic-beta"] == "header-beta,body-beta"
    assert "cookie" not in request.headers
    assert "x-api-key" not in request.headers
    assert json.loads(request.content) == {
        key: value for key, value in BODY.items() if key != "betas"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, *HistoryMode])
async def test_count_measures_the_history_messages_would_send(mode):
    carrier = encode_replay(
        ReplayRecord(
            ReplayOrigin("other", "responses", "https://other.test/v1", "", "model"),
            {
                "type": "reasoning",
                "id": "rs_a",
                "summary": [{"type": "summary_text", "text": "Second"}],
            },
        )
    )
    body: JsonObject = {
        "model": "claude-test",
        "max_tokens": 16,
        "messages": [
            {"role": "user", "content": "First"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "First"},
                    {"type": "text", "text": "One"},
                ],
            },
            {"role": "user", "content": "Next"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "Second", "signature": carrier},
                    {"type": "tool_use", "id": "t1", "name": "look", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
                ],
            },
        ],
    }
    sent = {}

    def handle(request):
        sent[request.url.path] = json.loads(request.content)
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 5})
        return httpx.Response(200, json={"type": "message", "content": []})

    cache = HistoryModeCache()
    if mode is not None:
        key = ("anthropic", "https://api.anthropic.com/v1", "messages", "claude-test")
        cache.update(key, 0, mode)
    p = provider(handle, history_cache=cache)
    try:
        # Count first: Messages may teach the cache, and counting must not.
        assert await p.count_message_tokens(body) == 5
        async for _ in p.stream_native_messages(NativeMessagesRequest(body)):
            pass
    finally:
        await p.cleanup()
    counted = sent["/v1/messages/count_tokens"]
    assert counted == sent["/v1/messages"]
    assert not any(
        is_replay(block.get("signature"))
        for message in counted["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": {"message": "private-upstream-text"}}),
        httpx.Response(429, headers={"retry-after": "60"}),
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"input_tokens": "12"}),
        httpx.Response(200, json={"input_tokens": True}),
        httpx.Response(200, json={"input_tokens": -1}),
    ],
)
async def test_unusable_response_is_one_attempt_without_leaking_detail(response):
    calls = []

    def handle(request):
        calls.append(request)
        return response

    p = provider(handle, max_attempts=5)
    try:
        with patch(
            "free_claude_code.providers.anthropic.provider.logger.warning"
        ) as warning:
            assert await p.count_message_tokens(BODY) is None
    finally:
        await p.cleanup()
    assert len(calls) == 1
    warning.assert_called_once()
    assert "private-upstream-text" not in str(warning.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [httpx.ConnectError("offline"), httpx.ReadTimeout("slow")]
)
async def test_network_failure_has_no_count(error):
    def handle(request):
        raise error

    p = provider(handle)
    try:
        assert await p.count_message_tokens(BODY) is None
    finally:
        await p.cleanup()


@pytest.mark.asyncio
async def test_invalid_beta_header_has_no_count_and_sends_nothing():
    def handle(request):
        raise AssertionError("An invalid request must not be sent")

    p = provider(handle)
    try:
        headers = {"anthropic-beta": "not a token"}
        assert await p.count_message_tokens(BODY, request_headers=headers) is None
    finally:
        await p.cleanup()


@pytest.mark.asyncio
async def test_programming_error_is_not_reported_as_unavailable():
    def handle(request):
        raise RuntimeError("bug")

    p = provider(handle)
    try:
        with pytest.raises(RuntimeError, match="bug"):
            await p.count_message_tokens(BODY)
    finally:
        await p.cleanup()


@pytest.mark.asyncio
async def test_rate_limited_count_does_not_delay_messages_admission():
    p = provider(lambda request: httpx.Response(429, headers={"retry-after": "60"}))
    try:
        with patch.object(
            p._admission, "start_execution", wraps=p._admission.start_execution
        ) as start:
            assert await p.count_message_tokens(BODY) is None
        start.assert_not_called()
    finally:
        await p.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_excess_counts_skip_upstream_and_slots_are_returned(cancel):
    sent = 0
    saturated = asyncio.Event()
    proceed = asyncio.Event()

    async def handle(request):
        nonlocal sent
        sent += 1
        if sent == MAX_CONCURRENT_TOKEN_COUNTS:
            saturated.set()
        await proceed.wait()
        return httpx.Response(200, json={"input_tokens": 7})

    p = provider(handle)
    try:
        active = [
            asyncio.create_task(p.count_message_tokens(BODY))
            for _ in range(MAX_CONCURRENT_TOKEN_COUNTS)
        ]
        await asyncio.wait_for(saturated.wait(), 2)
        excess = [p.count_message_tokens(BODY) for _ in range(20)]
        assert await asyncio.wait_for(asyncio.gather(*excess), 2) == [None] * 20
        assert sent == MAX_CONCURRENT_TOKEN_COUNTS

        if cancel:
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
        proceed.set()
        if not cancel:
            assert await asyncio.gather(*active) == [7] * len(active)
        assert await p.count_message_tokens(BODY) == 7
    finally:
        proceed.set()
        await p.cleanup()
