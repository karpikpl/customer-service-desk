from __future__ import annotations

import httpx
import pytest
from starlette.testclient import TestClient

from service_desk.config import Credentials, SnowPolicy
from service_desk.knowledge_mcp import KEY_HEADER, create_knowledge_mcp
from service_desk.servicenow import SnowClient

KEY = "synthetic-knowledge-key-" + "0" * 40


@pytest.fixture
def mcp_endpoint():
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.params["sysparm_query"].endswith("unavailable"):
            return httpx.Response(503, text="Private upstream diagnostics must not be exposed.")
        return httpx.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": "a" * 32,
                        "number": "KB0010001",
                        "short_description": "Printer offline",
                        "text": "Ask the employee to check the printer power.",
                    }
                ]
            },
        )

    snow = SnowClient(
        "https://example.service-now.com",
        Credentials(username="synthetic-user", password="synthetic-password"),
        SnowPolicy(allow_create=True, allow_comments=True),
        transport=httpx.MockTransport(handle),
    )
    app = create_knowledge_mcp(snow, KEY, allowed_hosts=["testserver"])
    with TestClient(app, base_url="https://testserver") as client:
        client.headers.update({KEY_HEADER: KEY, "Accept": "application/json, text/event-stream"})
        yield client, requests


def rpc(client, method, params=None):
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_mcp_lists_only_read_only_knowledge_tool(mcp_endpoint):
    client, requests = mcp_endpoint
    initialized = rpc(
        client,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "knowledge-test", "version": "1"},
        },
    )
    assert initialized["serverInfo"]["name"] == "servicenow_knowledge_mcp"
    [tool] = rpc(client, "tools/list")["tools"]
    assert tool["name"] == "servicenow_search_knowledge"
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["annotations"]["destructiveHint"] is False
    assert "outputSchema" in tool
    assert requests == []


@pytest.mark.parametrize("key", [None, "incorrect-key"])
def test_mcp_authentication_precedes_source_access(mcp_endpoint, key):
    client, requests = mcp_endpoint
    del client.headers[KEY_HEADER]
    headers = {} if key is None else {KEY_HEADER: key}
    response = client.post("/mcp", headers=headers, json={"method": "tools/list"})
    assert response.status_code == 401
    assert client.get("/healthz").json() == {"status": "ok"}
    assert requests == []


def test_mcp_rejects_duplicate_credentials(mcp_endpoint):
    client, requests = mcp_endpoint
    del client.headers[KEY_HEADER]
    response = client.post(
        "/mcp",
        headers=[(KEY_HEADER, KEY), (KEY_HEADER, KEY)],
        json={"method": "tools/list"},
    )
    assert response.status_code == 401
    assert requests == []


def test_mcp_preserves_published_active_search_boundary_and_source_evidence(mcp_endpoint):
    client, requests = mcp_endpoint
    result = rpc(
        client,
        "tools/call",
        {"name": "servicenow_search_knowledge", "arguments": {"query": "printer"}},
    )
    assert result.get("isError") is not True
    [document] = result["structuredContent"]["results"]
    assert document["number"] == "KB0010001"
    assert document["content"] == "Ask the employee to check the printer power."
    assert document["url"] == ("https://example.service-now.com/kb_view.do?sys_kb_id=" + "a" * 32)
    assert "integration account" in result["structuredContent"]["visibility"]
    [request] = requests
    assert request.method == "GET"
    assert request.url.path == "/api/now/table/kb_knowledge"
    assert request.url.params["sysparm_query"] == (
        "workflow_state=published^active=true^short_descriptionLIKEprinter"
    )
    assert request.url.params["sysparm_limit"] == "3"


def test_mcp_source_client_survives_independent_http_requests(mcp_endpoint):
    client, requests = mcp_endpoint
    rpc(client, "tools/list")
    for _ in range(2):
        result = rpc(
            client,
            "tools/call",
            {"name": "servicenow_search_knowledge", "arguments": {"query": "printer"}},
        )
        assert result.get("isError") is not True
        assert len(result["structuredContent"]["results"]) == 1
    assert len(requests) == 2


@pytest.mark.parametrize("query", ["a", "printer^ORactive=false", "x" * 121])
def test_mcp_rejects_invalid_search_without_source_request(mcp_endpoint, query):
    client, requests = mcp_endpoint
    result = rpc(
        client,
        "tools/call",
        {"name": "servicenow_search_knowledge", "arguments": {"query": query}},
    )
    assert result["isError"] is True
    assert requests == []


def test_mcp_does_not_expose_writes_or_private_upstream_errors(mcp_endpoint):
    client, requests = mcp_endpoint
    unknown = rpc(
        client,
        "tools/call",
        {"name": "create_incident", "arguments": {"description": "Never submit this"}},
    )
    assert unknown["isError"] is True
    assert requests == []
    failed = rpc(
        client,
        "tools/call",
        {"name": "servicenow_search_knowledge", "arguments": {"query": "unavailable"}},
    )
    assert failed["isError"] is True
    assert "Private upstream diagnostics" not in str(failed)
    assert all(request.method == "GET" for request in requests)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "untrusted.example"}, 421),
        ({"Origin": "https://untrusted.example"}, 403),
    ],
)
def test_mcp_rejects_untrusted_host_and_origin(mcp_endpoint, headers, status):
    client, requests = mcp_endpoint
    response = client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert response.status_code == status
    assert requests == []
