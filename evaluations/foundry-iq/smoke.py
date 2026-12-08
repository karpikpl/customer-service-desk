"""Opt-in, billable Foundry IQ check using public documents, without an agent."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from azure.identity.aio import AzureCliCredential

API_VERSION = "2026-11-01-preview"


def trusted_endpoint(value: str, suffix: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not (parsed.hostname or "").endswith(suffix)
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError(f"Expected an HTTPS endpoint under {suffix}")
    return value.rstrip("/")


def public_citations(result: dict[str, Any], source_name: str) -> list[dict[str, str]]:
    activities = {item["id"]: item for item in result["activity"]}
    citations = []
    for reference in result["references"]:
        activity = activities[reference["activitySource"]]
        if (
            reference["type"] != "mcpServer"
            or activity.get("knowledgeSourceName") != source_name
            or reference.get("toolName") != "microsoft_docs_search"
        ):
            raise RuntimeError("IQ returned an unexpected reference attribution")
        document = reference["sourceData"]
        if isinstance(document.get("content"), str):
            document = json.loads(document["content"])
        url = str(document.get("contentUrl", ""))
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "learn.microsoft.com"
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or not document.get("title")
            or not document.get("content")
        ):
            raise RuntimeError("IQ reference is missing trustworthy public document evidence")
        citations.append({"title": document["title"], "url": url})
    return citations


async def evaluate(endpoint: str, model_uri: str, tenant: str) -> dict[str, Any]:
    endpoint = trusted_endpoint(endpoint, ".search.windows.net")
    model_uri = trusted_endpoint(model_uri, ".azure-api.net")
    suffix = uuid4().hex[:12]
    source_name = f"desk-iq-public-{suffix}"
    kb_name = f"desk-iq-planner-{suffix}"
    negative_name = f"desk-iq-retriever-{suffix}"
    cleanup_paths: list[str] = []
    report: dict[str, Any] = {"api_version": API_VERSION, "agent_invoked": False}
    secrets: list[str] = []

    async with (
        AzureCliCredential(tenant_id=tenant) as credential,
        httpx.AsyncClient(timeout=180, follow_redirects=False) as client,
    ):

        async def request(method: str, path: str, **kwargs: Any) -> httpx.Response:
            token = (await credential.get_token("https://search.azure.com/.default")).token
            secrets.append(token)
            return await client.request(
                method,
                endpoint + "/" + path,
                params={"api-version": API_VERSION},
                headers={"Authorization": "Bearer " + token},
                **kwargs,
            )

        def checked(response: httpx.Response, operation: str) -> dict[str, Any]:
            if response.status_code not in (200, 201):
                message = response.text[:3000]
                for secret in secrets:
                    message = message.replace(secret, "[redacted]")
                raise RuntimeError(f"{operation}: HTTP {response.status_code}: {message}")
            return response.json()

        query = {
            "intents": [
                {
                    "type": "semantic",
                    "search": "How does an Azure AI Search MCP Server knowledge source "
                    "connect to an MCP server, and which retrieval reasoning efforts "
                    "does it support?",
                }
            ],
            "retrievalReasoningEffort": {"kind": "medium"},
            "outputMode": "extractiveData",
            "includeActivity": True,
            "maxRuntimeInSeconds": 120,
            "maxOutputDocuments": 3,
            "maxOutputSize": 6000,
            "knowledgeSourceParams": [
                {
                    "knowledgeSourceName": source_name,
                    "kind": "mcpServer",
                    "includeReferences": True,
                    "includeReferenceSourceData": True,
                    "failOnError": True,
                }
            ],
        }
        try:
            cleanup_paths.append(f"knowledgesources/{source_name}")
            source = checked(
                await request(
                    "PUT",
                    cleanup_paths[-1],
                    json={
                        "name": source_name,
                        "kind": "mcpServer",
                        "description": "Public documentation only; standalone IQ evaluation.",
                        "mcpServerParameters": {
                            "serverURL": "https://learn.microsoft.com/api/mcp",
                            "tools": [
                                {
                                    "name": "microsoft_docs_search",
                                    "outputParsing": {"kind": "auto"},
                                    "resultsProcessing": "none",
                                    "maxOutputTokens": 3000,
                                }
                            ],
                        },
                    },
                ),
                "Create public MCP source",
            )
            report["source_kind"] = source["kind"]
            model_token = (await credential.get_token("https://ai.azure.com/.default")).token
            secrets.append(model_token)
            cleanup_paths.append(f"knowledgebases/{kb_name}")
            checked(
                await request(
                    "PUT",
                    cleanup_paths[-1],
                    json={
                        "name": kb_name,
                        "knowledgeSources": [{"name": source_name}],
                        "models": [
                            {
                                "kind": "openAICompatible",
                                "openAICompatibleParameters": {
                                    "uri": model_uri,
                                    "modelName": "gpt-5.2",
                                    "headers": {"Authorization": "Bearer " + model_token},
                                },
                            }
                        ],
                        "retrievalReasoningEffort": {"kind": "medium"},
                        "outputMode": "extractiveData",
                    },
                ),
                "Create GPT-5.2 knowledge base",
            )
            result = checked(
                await request("POST", f"knowledgebases/{kb_name}/retrieve", json=query),
                "Retrieve public MCP knowledge",
            )
            if not result.get("references") or not result.get("response"):
                raise RuntimeError("IQ returned no grounded response or references")
            activities = result.get("activity", [])
            if any(activity.get("error") for activity in activities):
                raise RuntimeError("IQ reported a source or planning failure")
            if not any(a.get("knowledgeSourceName") == source_name for a in activities):
                raise RuntimeError("IQ did not report querying the configured MCP source")
            report["public_citations"] = public_citations(result, source_name)
            report["retrieval"] = result

            cleanup_paths.append(f"knowledgebases/{negative_name}")
            report["retriever_only_mcp"] = {}
            for effort in ("minimal", "medium"):
                negative = await request(
                    "PUT",
                    cleanup_paths[-1],
                    json={
                        "name": negative_name,
                        "knowledgeSources": [{"name": source_name}],
                        "models": [{"kind": "microsoftRetriever1"}],
                        "retrievalReasoningEffort": {"kind": effort},
                        "outputMode": "extractiveData",
                    },
                )
                if negative.status_code in (200, 201):
                    negative = await request(
                        "POST",
                        f"knowledgebases/{negative_name}/retrieve",
                        json={**query, "retrievalReasoningEffort": {"kind": effort}},
                    )
                if negative.status_code != 400:
                    raise RuntimeError(
                        f"Expected HTTP 400 for Retriever-1-only MCP retrieval ({effort}), "
                        f"received {negative.status_code}"
                    )
                error = negative.json().get("error", {})
                message = str(error.get("message", ""))
                reason_words = ("minimal", "reasoning", "retriever")
                if not any(word in message.lower() for word in reason_words):
                    raise RuntimeError("Negative check failed for an unrelated reason")
                report["retriever_only_mcp"][effort] = {
                    "status": negative.status_code,
                    "error": error,
                }
        finally:
            failures = []
            for path in reversed(cleanup_paths):
                response = await request("DELETE", path)
                if response.status_code not in (200, 204, 404):
                    failures.append(f"{path}: HTTP {response.status_code}")
            if failures:
                raise RuntimeError("Evaluation object cleanup failed: " + "; ".join(failures))
    report["temporary_objects_deleted"] = True
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--model-uri", required=True)
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    report = asyncio.run(evaluate(args.endpoint, args.model_uri, args.tenant))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
