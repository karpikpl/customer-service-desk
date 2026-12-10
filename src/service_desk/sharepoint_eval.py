"""Opt-in delegated SharePoint checks using a tenant-owned public client."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from azure.core.credentials import TokenCredential
from azure.core.exceptions import ClientAuthenticationError
from azure.identity import DeviceCodeCredential

GRAPH_SCOPES = (
    "https://graph.microsoft.com/User.Read",
    "https://graph.microsoft.com/Files.Read.All",
    "https://graph.microsoft.com/Sites.Read.All",
)


def device_credential(tenant_id: str, client_id: str) -> DeviceCodeCredential:
    tenant_id, client_id = str(UUID(tenant_id)), str(UUID(client_id))
    if client_id == "04b07795-8ddb-461a-bbee-02f9e1bf7b46":
        raise ValueError("Use a tenant-owned app registration, not the Azure CLI client.")

    def prompt(uri: str, code: str, _: datetime) -> None:
        print(
            f"Sign in to Customer Service Desk IQ Evaluation at {uri} with code {code}", flush=True
        )

    return DeviceCodeCredential(
        tenant_id=tenant_id,
        client_id=client_id,
        prompt_callback=prompt,
        timeout=900,
    )


async def probe(
    credential: TokenCredential,
    expected_user: str,
    question: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, object]:
    if not expected_user.strip() or not 2 <= len(question.strip()) <= 1500:
        raise ValueError("An expected user and a question of 2-1500 characters are required.")
    token = await asyncio.to_thread(credential.get_token, *GRAPH_SCOPES)
    async with httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0/",
        headers={"Authorization": "Bearer " + token.token},
        transport=transport,
        follow_redirects=False,
        timeout=60,
    ) as client:
        identity = await client.get("me", params={"$select": "id,userPrincipalName,userType"})
        if identity.status_code != 200:
            raise RuntimeError("Graph could not verify the signed-in user.")
        username = identity.json().get("userPrincipalName")
        if not isinstance(username, str) or username.casefold() != expected_user.strip().casefold():
            raise RuntimeError("The signed-in user does not match the requested test identity.")
        root = await client.get("sites/root", params={"$select": "webUrl"})
        report: dict[str, object] = {
            "authenticated_user": username,
            "agent_invoked": False,
            "root_site_status": root.status_code,
        }
        if root.status_code == 200:
            report["root_site_url"] = root.json().get("webUrl")
        result = await client.post(
            "copilot/retrieval",
            json={
                "queryString": question,
                "dataSource": "sharePoint",
                "maximumNumberOfResults": 3,
                "resourceMetadata": ["Title"],
            },
        )
        report["graph_retrieval_status"] = result.status_code
        if result.status_code != 200:
            try:
                error = result.json().get("error", {})
            except ValueError:
                error = {}
            report["error_code"] = str(error.get("code", ""))
            report["error_message"] = str(error.get("message", ""))[:1500].replace(
                token.token, "[redacted]"
            )
            return report
        hits = result.json().get("retrievalHits")
        if not isinstance(hits, list):
            raise RuntimeError("Graph returned an unexpected retrieval response.")
        urls = []
        for hit in hits:
            url = hit.get("webUrl", "")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not (parsed.hostname or "").endswith(".sharepoint.com")
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
            ):
                raise RuntimeError("Graph returned an unexpected SharePoint citation.")
            urls.append(url)
        report["result_count"] = len(hits)
        report["citation_urls"] = urls
        return report


async def run(args: argparse.Namespace) -> int:
    with device_credential(args.tenant_id, args.client_id) as credential:
        report = await probe(credential, args.expected_user, args.question)
    print(json.dumps(report, indent=2))
    return 0 if report["graph_retrieval_status"] == 200 else 2


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--expected-user", required=True)
    parser.add_argument(
        "--question", default="How do employees request help with workplace IT problems?"
    )
    try:
        sys.exit(asyncio.run(run(parser.parse_args())))
    except ClientAuthenticationError:
        parser.exit(2, "Sign-in failed or expired. Rerun the check for a fresh code.\n")
    except (httpx.HTTPError, RuntimeError, ValueError) as error:
        parser.exit(2, f"SharePoint check failed: {error}\n")


if __name__ == "__main__":
    main()
