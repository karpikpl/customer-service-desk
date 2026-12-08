from __future__ import annotations

from functools import partial
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from azure.ai.agentserver.responses import FileResponseStore
from microsoft_agents.hosting.core import MemoryStorage

from service_desk.config import Settings
from service_desk.identity import IdentityMapper
from service_desk.main import Runtime, create_host
from service_desk.responses import DeskServerHost

from .test_config import settings_values


@pytest.fixture
def postman_activity():
    return {
        "type": "message",
        "id": str(uuid4()),
        "channelId": "webchat",
        "serviceUrl": "https://webchat.botframework.com/",
        "deliveryMode": "expectReplies",
        "from": {"id": "postman-user-001", "name": "Postman Test User"},
        "recipient": {"id": "customer-service-desk", "name": "Customer Service Desk"},
        "conversation": {"id": f"postman-{uuid4()}"},
        "text": "Hello Customer Service Desk, can you confirm that you received this message?",
        "locale": "en-US",
    }


@pytest.fixture
async def activity_endpoint(monkeypatch, tmp_path, mapping):
    monkeypatch.delenv("FOUNDRY_HOSTING_ENVIRONMENT", raising=False)
    monkeypatch.setenv("AGENTSERVER_STATE_ROOT", str(tmp_path))
    settings = Settings(**settings_values())
    runtime = object.__new__(Runtime)
    runtime.settings = settings
    runtime.initialize = AsyncMock()
    runtime.mapper = IdentityMapper(settings.tenant_id, mapping)
    runtime.snow = Mock()
    runtime.agent = Mock()
    runtime.pending = set()
    runtime.close = AsyncMock()
    monkeypatch.setattr("service_desk.main.Runtime", lambda _: runtime)
    monkeypatch.setattr(
        "service_desk.main.DeskServerHost",
        partial(
            DeskServerHost,
            storage=MemoryStorage(),
            store=FileResponseStore(storage_dir=tmp_path / "responses"),
            configure_observability=None,
        ),
    )
    state_open = AsyncMock()
    monkeypatch.setattr("service_desk.main.FoundryState.open", state_open)
    host = create_host(settings)
    monkeypatch.setenv("FOUNDRY_HOSTING_ENVIRONMENT", "hosted")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=host),
        base_url="http://test",
        headers={"x-agent-foundry-call-id": "postman-call"},
    ) as client:
        yield client, runtime
    state_open.assert_not_awaited()
    assert runtime.agent.mock_calls == []
    assert runtime.snow.mock_calls == []


@pytest.mark.parametrize(
    ("text", "notice"),
    [
        (None, "Unable to continue"),
        ("Hello", "Personal chat only"),
    ],
)
async def test_webchat_expect_replies_returns_personal_chat_notice(
    activity_endpoint, postman_activity, text, notice
):
    client, _ = activity_endpoint
    if text is not None:
        postman_activity["text"] = text
    response = await client.post("/activity/messages", json=postman_activity)

    assert response.status_code == 200, response.text
    [reply] = response.json()["activities"]
    assert reply["type"] == "message"
    assert reply["conversation"]["id"] == postman_activity["conversation"]["id"]
    assert reply["recipient"]["id"] == postman_activity["from"]["id"]
    assert reply["from"]["id"] == "customer-service-desk"
    [attachment] = reply["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    card = attachment["content"]
    assert notice in str(card)
    assert "Teams personal chat" in str(card)
    assert "Postman Test User" not in str(card)


async def test_teams_expect_replies_returns_personalized_welcome(
    activity_endpoint, postman_activity, mapping
):
    client, runtime = activity_endpoint
    identity = mapping[0]
    postman_activity.update(
        channelId="msteams",
        text="Hello",
        conversation={
            "id": postman_activity["conversation"]["id"],
            "conversationType": "personal",
            "tenantId": identity.tenant_id,
        },
        channelData={"tenant": {"id": identity.tenant_id}},
    )
    postman_activity["from"]["aadObjectId"] = identity.object_id
    response = await client.post("/activity/messages", json=postman_activity)

    assert response.status_code == 200, response.text
    [reply] = response.json()["activities"]
    [attachment] = reply["attachments"]
    card = attachment["content"]
    assert "Postman Test User" in str(card)
    assert "Customer Service Desk" in str(card)
    runtime.initialize.assert_not_awaited()


async def test_activity_endpoint_rejects_malformed_json(activity_endpoint):
    client, runtime = activity_endpoint
    response = await client.post(
        "/activity/messages",
        content='{"type":',
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 400, response.text
    assert "error" in response.json()
    runtime.initialize.assert_not_awaited()
