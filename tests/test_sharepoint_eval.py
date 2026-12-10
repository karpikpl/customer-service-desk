from __future__ import annotations

import json
from unittest.mock import Mock

import httpx
import pytest
from azure.core.credentials import AccessToken
from azure.core.exceptions import ClientAuthenticationError

from service_desk.sharepoint_eval import GRAPH_SCOPES, device_credential, probe


def test_azure_cli_client_is_rejected_before_starting_data_access():
    with pytest.raises(ValueError, match="tenant-owned"):
        device_credential(
            "00000000-0000-0000-0000-000000000001",
            "04b07795-8ddb-461a-bbee-02f9e1bf7b46",
        )


async def test_wrong_user_prevents_sharepoint_requests():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"userPrincipalName": "other@example.test"})

    credential = Mock()
    credential.get_token.return_value = AccessToken("synthetic-token", 9999999999)
    with pytest.raises(RuntimeError, match="identity"):
        await probe(
            credential,
            "member@example.test",
            "Find IT help.",
            transport=httpx.MockTransport(handle),
        )
    assert [request.url.path for request in requests] == ["/v1.0/me"]


@pytest.mark.parametrize("status", [401, 302])
async def test_failed_identity_verification_does_not_follow_redirects_or_query_sharepoint(status):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://untrusted.example/"})

    credential = Mock()
    credential.get_token.return_value = AccessToken("synthetic-token", 9999999999)
    with pytest.raises(RuntimeError, match="verify"):
        await probe(
            credential,
            "member@example.test",
            "Find IT help.",
            transport=httpx.MockTransport(handle),
        )
    assert [request.url.path for request in requests] == ["/v1.0/me"]


async def test_missing_delegated_token_never_contacts_sharepoint():
    credential = Mock()
    credential.get_token.side_effect = ClientAuthenticationError("No delegated token")
    handler = Mock(side_effect=AssertionError("No HTTP request should be sent"))
    with pytest.raises(ClientAuthenticationError):
        await probe(
            credential,
            "member@example.test",
            "Find IT help.",
            transport=httpx.MockTransport(handler),
        )
    handler.assert_not_called()


@pytest.mark.parametrize("retrieval_status", [200, 403])
async def test_delegated_probe_uses_graph_only_and_reports_real_retrieval_status(retrieval_status):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "graph.microsoft.com"
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"userPrincipalName": "Member@example.test"})
        if request.url.path.endswith("/sites/root"):
            return httpx.Response(200, json={"webUrl": "https://example.sharepoint.com"})
        assert json.loads(request.content)["dataSource"] == "sharePoint"
        if retrieval_status == 403:
            return httpx.Response(
                403, json={"error": {"code": "accessDenied", "message": "Denied"}}
            )
        return httpx.Response(
            200,
            json={
                "retrievalHits": [{"webUrl": "https://example.sharepoint.com/sites/it/help.docx"}]
            },
        )

    credential = Mock()
    credential.get_token.return_value = AccessToken("synthetic-token", 9999999999)
    report = await probe(
        credential,
        "member@example.test",
        "Find IT help.",
        transport=httpx.MockTransport(handle),
    )
    credential.get_token.assert_called_once_with(*GRAPH_SCOPES)
    assert report["graph_retrieval_status"] == retrieval_status
    assert report["agent_invoked"] is False
    if retrieval_status == 200:
        assert report["result_count"] == 1
    else:
        assert report["error_code"] == "accessDenied"
        assert "result_count" not in report
    assert [request.method for request in requests] == ["GET", "GET", "POST"]
