"""The count_tokens route prefers the selected provider's own exact count."""

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from free_claude_code.config.model_refs import ModelFallback
from free_claude_code.config.settings import Settings
from tests.api.support import create_test_app, provider_manager_for_app
from tests.providers.test_anthropic_provider import provider

URL = "/v1/messages/count_tokens"
BODY = {
    "model": "claude-sonnet-client-alias",
    "messages": [{"role": "user", "content": "hello"}],
}
ESTIMATE = "free_claude_code.api.routes.get_token_count"


def app_with(handler, **settings):
    values = {"MODEL": "anthropic/selected", "ANTHROPIC_API_KEY": "key", **settings}
    return create_test_app(
        Settings.model_validate(values), providers={"anthropic": provider(handler)}
    )


def must_not_send(request):
    raise AssertionError("Counting must not contact Anthropic")


def test_exact_count_replaces_estimate_and_sends_the_routed_model():
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"input_tokens": 4321})

    app = app_with(handle)
    with (
        patch(ESTIMATE, side_effect=AssertionError("Exact counts need no estimate")),
        patch("free_claude_code.api.handlers.token_count.trace_event") as trace,
        TestClient(app) as client,
    ):
        response = client.post(URL, json=BODY)
    assert response.status_code == 200, response.text
    assert response.json() == {"input_tokens": 4321}
    assert sent == [{**BODY, "model": "selected"}]
    completed = next(c.kwargs for c in trace.call_args_list if "exact" in c.kwargs)
    assert completed["exact"] is True
    assert completed["input_tokens"] == 4321
    assert provider_manager_for_app(app)._current.active_leases == 0


def test_exact_zero_is_not_mistaken_for_a_missing_count():
    app = app_with(lambda request: httpx.Response(200, json={"input_tokens": 0}))
    with patch(ESTIMATE, return_value=99), TestClient(app) as client:
        assert client.post(URL, json=BODY).json() == {"input_tokens": 0}


def test_upstream_failure_falls_back_to_the_estimate():
    app = app_with(lambda request: httpx.Response(503))
    with patch(ESTIMATE, return_value=99), TestClient(app) as client:
        response = client.post(URL, json=BODY)
    assert response.status_code == 200, response.text
    assert response.json() == {"input_tokens": 99}
    assert provider_manager_for_app(app)._current.active_leases == 0


def test_slow_upstream_falls_back_at_the_deadline():
    async def handle(request):
        await asyncio.Event().wait()

    app = app_with(handle)
    with (
        patch(
            "free_claude_code.api.handlers.token_count.EXACT_COUNT_TIMEOUT_SECONDS",
            0.05,
        ),
        patch(ESTIMATE, return_value=99),
        TestClient(app) as client,
    ):
        response = client.post(URL, json=BODY)
    assert response.json() == {"input_tokens": 99}
    assert provider_manager_for_app(app)._current.active_leases == 0


@pytest.mark.parametrize(
    "settings",
    [
        {"ANTHROPIC_API_KEY": ""},
        {"ANTHROPIC_API_KEY": "  "},
        {"MODEL": "nvidia_nim/selected"},
        {
            "MODEL": "nvidia_nim/selected",
            "MODEL_FALLBACKS": [ModelFallback(model="anthropic/backup")],
        },
    ],
)
def test_prompt_stays_local_unless_anthropic_is_the_configured_primary(settings):
    app = app_with(must_not_send, **settings)
    with patch(ESTIMATE, return_value=99), TestClient(app) as client:
        response = client.post(URL, json=BODY)
    assert response.status_code == 200, response.text
    assert response.json() == {"input_tokens": 99}


def test_empty_messages_are_rejected_before_contacting_anthropic():
    app = app_with(must_not_send)
    with TestClient(app) as client:
        response = client.post(URL, json={**BODY, "messages": []})
    assert response.status_code == 400
    assert provider_manager_for_app(app)._current.active_leases == 0
