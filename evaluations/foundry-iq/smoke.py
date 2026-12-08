"""Opt-in, billable Foundry IQ/MCP retrieval checks, without an agent."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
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


def document_citations(
    result: dict[str, Any], source_name: str, tool: str, origin: str
) -> list[dict[str, str]]:
    activities = {item["id"]: item for item in result["activity"]}
    citations = []
    for reference in result["references"]:
        activity = activities[reference["activitySource"]]
        if (
            reference["type"] != "mcpServer"
            or activity.get("knowledgeSourceName") != source_name
            or reference.get("toolName") != tool
        ):
            raise RuntimeError("IQ returned an unexpected reference attribution")
        document = reference["sourceData"]
        if isinstance(document.get("content"), str):
            try:
                nested = json.loads(document["content"])
            except ValueError:
                nested = None
            if isinstance(nested, dict) and "title" in nested and "content" in nested:
                document = nested
        url = str(
            reference.get("citationUrl") or document.get("url") or document.get("contentUrl") or ""
        )
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != urlsplit(origin).hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or not isinstance(document.get("title"), str)
            or not document["title"].strip()
            or not isinstance(document.get("content"), str)
            or not document["content"].strip()
        ):
            raise RuntimeError("IQ reference is missing trustworthy document evidence")
        citation = {"title": document["title"], "url": url}
        if document.get("number"):
            citation["number"] = document["number"]
        citations.append(citation)
    return citations


async def evaluate(
    endpoint: str,
    model_uri: str,
    tenant: str,
    *,
    mcp_url: str = "https://learn.microsoft.com/api/mcp",
    mcp_key: str = "",
    snow_origin: str = "",
    question: str = "",
    expected_article: str = "",
) -> dict[str, Any]:
    endpoint = trusted_endpoint(endpoint, ".search.windows.net")
    model_uri = trusted_endpoint(model_uri, ".azure-api.net")
    if snow_origin:
        snow_origin = trusted_endpoint(snow_origin, ".service-now.com")
        mcp_url = trusted_endpoint(mcp_url, ".azurecontainerapps.io")
        if not mcp_key:
            raise ValueError("The ServiceNow MCP API key is required")
    elif mcp_url != "https://learn.microsoft.com/api/mcp":
        raise ValueError("Configure the ServiceNow origin for a private MCP evaluation")
    tool = "servicenow_search_knowledge" if snow_origin else "microsoft_docs_search"
    question = question or (
        "The office printer is offline. Find the troubleshooting instructions "
        "and the first checks I should perform."
        if snow_origin
        else "How does an Azure AI Search MCP Server knowledge source connect "
        "to an MCP server, and which retrieval reasoning efforts does it support?"
    )
    suffix = uuid4().hex[:12]
    source_name = f"desk-iq-{'snow' if snow_origin else 'public'}-{suffix}"
    kb_name = f"desk-iq-planner-{suffix}"
    negative_name = f"desk-iq-retriever-{suffix}"
    cleanup_paths: list[str] = []
    report: dict[str, Any] = {"api_version": API_VERSION, "agent_invoked": False}
    secrets = [mcp_key] if mcp_key else []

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
                    "search": question,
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
        source_parameters: dict[str, Any] = {
            "serverURL": mcp_url,
            "tools": [
                {
                    "name": tool,
                    "outputParsing": (
                        {
                            "kind": "json",
                            "jsonParameters": {
                                "documentsPath": "$.results[*]",
                                "includeContext": False,
                            },
                        }
                        if snow_origin
                        else {"kind": "auto"}
                    ),
                    "resultsProcessing": "none",
                    "maxOutputTokens": 6000,
                }
            ],
        }
        if mcp_key:
            source_parameters["authentication"] = {
                "kind": "storedHeaders",
                "storedHeadersParameters": {"headers": {"x-service-desk-knowledge-key": mcp_key}},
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
                        "description": "Read-only standalone IQ evaluation.",
                        "mcpServerParameters": source_parameters,
                    },
                ),
                "Create read-only MCP source",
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
                "Retrieve MCP knowledge",
            )
            if not result.get("references") or not result.get("response"):
                raise RuntimeError("IQ returned no grounded response or references")
            activities = result.get("activity", [])
            if any(activity.get("error") for activity in activities):
                raise RuntimeError("IQ reported a source or planning failure")
            if not any(a.get("knowledgeSourceName") == source_name for a in activities):
                raise RuntimeError("IQ did not report querying the configured MCP source")
            report["citations"] = document_citations(
                result, source_name, tool, snow_origin or "https://learn.microsoft.com"
            )
            if expected_article and not any(
                citation.get("number") == expected_article for citation in report["citations"]
            ):
                raise RuntimeError("IQ did not return the independently verified article")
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
    parser.add_argument("--mcp-url", default="https://learn.microsoft.com/api/mcp")
    parser.add_argument("--mcp-key-file", type=Path)
    parser.add_argument("--snow-origin", default="")
    parser.add_argument("--question", default="")
    parser.add_argument("--expected-article", default="")
    args = parser.parse_args()
    report = asyncio.run(
        evaluate(
            args.endpoint,
            args.model_uri,
            args.tenant,
            mcp_url=args.mcp_url,
            mcp_key=args.mcp_key_file.read_text().strip() if args.mcp_key_file else "",
            snow_origin=args.snow_origin,
            question=args.question,
            expected_article=args.expected_article,
        )
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
