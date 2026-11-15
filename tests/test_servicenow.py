from __future__ import annotations

import httpx
import pytest

from service_desk.config import Credentials, SnowPolicy
from service_desk.models import DeskError
from service_desk.servicenow import SnowClient


async def test_reads_always_filter_caller_and_paginate(snow, principal, requests):
    result = await snow.list_incidents(principal, 2)
    assert result[0].state_label == "In progress"
    params = requests[0].url.params
    assert params["sysparm_query"].startswith("caller_id=" + principal.caller_id + "^")
    assert params["sysparm_limit"] == "5"
    assert params["sysparm_offset"] == "10"
    await snow.get_incident(principal, "INC0012345")
    assert requests[1].url.params["sysparm_query"].endswith("caller_id=" + principal.caller_id)


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
async def test_read_only_view_blocks_writes_without_changing_teams_policy(
    snow, principal, requests, method
):
    view = snow.read_only_view()
    await view.list_incidents(principal)
    assert requests[0].url.params["sysparm_query"].startswith("caller_id=" + principal.caller_id)
    with pytest.raises(DeskError, match="Responses evaluation"):
        await view._request(method, "incident", params={}, payload={"comments": "No write"})
    assert len(requests) == 1
    assert snow.policy.allow_create and snow.policy.allow_comments
    assert not view.policy.allow_create and not view.policy.allow_comments
    assert not view.policy.resolve_from and not view.policy.reopen_from
    assert view.http is snow.http


@pytest.mark.parametrize("number", ["INC1^ORcaller_idISNOTEMPTY", "../sys_user", "1", "INC1\n"])
async def test_query_injection_rejected_before_http(snow, principal, requests, number):
    with pytest.raises(DeskError):
        await snow.get_incident(principal, number)
    assert requests == []


async def test_response_ownership_rechecked(snow, principal, record):
    record["caller_id"] = "2" * 32
    with pytest.raises(DeskError, match="unavailable"):
        await snow.get_incident(principal, "INC0012345")


async def test_unknown_and_unauthorized_are_indistinguishable(policy, principal):
    async with httpx.AsyncClient():
        client = SnowClient(
            "https://mock.service-now.com",
            Credentials(username="x", password="y"),
            policy,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"result": []})),
        )
        try:
            with pytest.raises(DeskError, match="unavailable to your account"):
                await client.get_incident(principal, "INC999")
        finally:
            await client.close()


@pytest.mark.parametrize("status", [302, 401, 403, 429, 500])
async def test_api_errors_do_not_expose_response_or_retry(policy, principal, status):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            status, text="SECRET diagnostic", headers={"Location": "https://evil"}
        )

    client = SnowClient(
        "https://mock.service-now.com",
        Credentials(username="x", password="y"),
        policy,
        transport=httpx.MockTransport(handle),
    )
    try:
        with pytest.raises(DeskError) as caught:
            await client.list_incidents(principal)
        assert "SECRET" not in str(caught.value)
        assert len(calls) == 1
    finally:
        await client.close()


async def test_knowledge_covers_all_bases_without_extra_configuration():
    records = [
        {
            "sys_id": "b" * 32,
            "number": "KB123",
            "short_description": "Printing",
            "text": "Try a test page.",
        }
    ]
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"result": records})

    client = SnowClient(
        "https://mock.service-now.com",
        Credentials(username="x", password="y"),
        SnowPolicy(),
        transport=httpx.MockTransport(handle),
    )
    try:
        articles = await client.search_knowledge("printer")
        assert articles[0].url.startswith("https://mock.service-now.com/kb_view.do?")
        assert calls[0].url.params["sysparm_query"] == (
            "workflow_state=published^active=true^short_descriptionLIKEprinter"
        )
        with pytest.raises(DeskError):
            await client.search_knowledge("printer^ORactive=true")
    finally:
        await client.close()


@pytest.mark.parametrize("allowed_article", ["b" * 32, "d" * 32])
async def test_legacy_allowlist_does_not_restrict_published_knowledge(allowed_article):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "result": [
                    {
                        "sys_id": "b" * 32,
                        "number": "KB123",
                        "short_description": "Printer troubleshooting - remote checks",
                        "text": "Verify the selected queue.",
                    }
                ]
            },
        )

    client = SnowClient(
        "https://mock.service-now.com",
        Credentials(username="x", password="y"),
        SnowPolicy(
            employee_knowledge_bases=["c" * 32],
            employee_knowledge_articles=[allowed_article],
            knowledge_audience_verified=True,
        ),
        transport=httpx.MockTransport(handle),
    )
    try:
        assert len(await client.search_knowledge("Printer troubleshooting - remote checks")) == 1
        query = calls[0].url.params["sysparm_query"]
        assert "sys_idIN" not in query
        assert "kb_knowledge_base" not in query
        assert query.startswith("workflow_state=published^active=true^")
    finally:
        await client.close()
