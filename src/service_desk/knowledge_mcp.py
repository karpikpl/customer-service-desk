"""Authenticated, read-only MCP facade over the existing knowledge boundary."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from secrets import compare_digest
from typing import Annotated
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from service_desk.config import Credentials, SnowPolicy
from service_desk.models import DeskError
from service_desk.servicenow import SnowClient

KEY_HEADER = "x-service-desk-knowledge-key"


class KnowledgeMcpSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="KNOWLEDGE_MCP_", extra="ignore")

    snow_url: str
    username: SecretStr = Field(min_length=1)
    password: SecretStr = Field(min_length=1)
    api_key: SecretStr = Field(min_length=32)
    allowed_hosts: list[str] = Field(min_length=1)

    @field_validator("snow_url")
    @classmethod
    def instance_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Configure the HTTPS ServiceNow instance origin only")
        return value.rstrip("/")

    @field_validator("allowed_hosts")
    @classmethod
    def exact_hosts(cls, values: list[str]) -> list[str]:
        for value in values:
            if not value or any(char in value for char in "/*?#@ \r\n"):
                raise ValueError("Configure explicit MCP host names without wildcards or paths")
        return values


class KnowledgeDocument(BaseModel):
    number: str
    title: str
    content: str
    url: str


class KnowledgeSearchResult(BaseModel):
    results: list[KnowledgeDocument]
    visibility: str = "Published active articles visible to the integration account, not user ACLs."


class ApiKeyBoundary:
    def __init__(self, app: ASGIApp, api_key: str) -> None:
        if len(api_key) < 32:
            raise ValueError("A strong MCP API key is required")
        self.app = app
        self.key = api_key.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != "/healthz":
            keys = [
                value for name, value in scope["headers"] if name.lower() == KEY_HEADER.encode()
            ]
            if len(keys) != 1 or not compare_digest(keys[0], self.key):
                await JSONResponse({"error": "Unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_knowledge_mcp(snow: SnowClient, api_key: str, *, allowed_hosts: list[str]) -> ASGIApp:
    knowledge = snow.read_only_view()

    server = FastMCP(
        "servicenow_knowledge_mcp",
        instructions="Read-only support knowledge. No incidents or employee device access.",
        stateless_http=True,
        json_response=True,
        max_request_body_size=16384,
        log_level="WARNING",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{host}" for host in allowed_hosts],
        ),
    )

    @server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
        )
    )
    async def servicenow_search_knowledge(
        query: Annotated[
            str,
            Field(
                min_length=2,
                max_length=120,
                pattern=r"^[\w .-]+$",
                description="Title keywords, e.g. printer or VPN. No encoded query operators.",
            ),
        ],
    ) -> KnowledgeSearchResult:
        """Find up to three published active support articles by title keywords.

        Search uses the integration account, not delegated employee article ACLs.
        For a longer question, select a short topic keyword; try another topic if no results.
        Returns article numbers, titles, bounded article text, and original source URLs.
        Does not inspect devices, read incidents, or perform any operation described in articles.
        """
        try:
            articles = await knowledge.search_knowledge(query)
        except DeskError as exc:
            raise ToolError(
                "ServiceNow knowledge search failed. Check source access or use shorter keywords."
            ) from exc
        return KnowledgeSearchResult(
            results=[
                KnowledgeDocument(
                    number=article.number,
                    title=article.title,
                    content=article.text,
                    url=article.url,
                )
                for article in articles
            ]
        )

    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    app = server.streamable_http_app()
    session_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def application_lifespan(application: Starlette) -> AsyncIterator[None]:
        try:
            async with session_lifespan(application):
                yield None
        finally:
            await snow.close()

    app.router.lifespan_context = application_lifespan
    app.add_route("/healthz", health, methods=["GET"])
    return ApiKeyBoundary(app, api_key)


def run() -> None:
    import uvicorn

    settings = KnowledgeMcpSettings()
    snow = SnowClient(
        settings.snow_url,
        Credentials(username=settings.username, password=settings.password),
        SnowPolicy(),
    )
    uvicorn.run(
        create_knowledge_mcp(
            snow,
            settings.api_key.get_secret_value(),
            allowed_hosts=settings.allowed_hosts,
        ),
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
    )


if __name__ == "__main__":
    run()
