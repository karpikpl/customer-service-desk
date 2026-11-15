"""Read-only Responses adapter for the same agent used by Teams."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.responses import (
    ResponseContext,
    ResponsesAgentServerHost,
    ResponsesServerOptions,
    TextResponse,
)
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from service_desk import telemetry
from service_desk.activities import dispatch, prepare_case_message
from service_desk.models import DeskAccessError, DeskError

if TYPE_CHECKING:
    from service_desk.main import Runtime

logger = logging.getLogger("service_desk.responses")


class EvaluationClientError(DeskError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


_client_errors: ContextVar[list[EvaluationClientError] | None] = ContextVar(
    "evaluation_client_errors", default=None
)


class EvaluationErrors:
    """Translate only declared pre-response failures, not arbitrary backend exceptions."""

    def __init__(self, app: ASGIApp, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        errors: list[EvaluationClientError] = []
        token = _client_errors.set(errors)
        start: Message | None = None
        sent = False
        replaced = False

        async def checked_send(message: Message) -> None:
            nonlocal start, sent, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] == "http.response.body" and not sent:
                if errors:
                    error = errors[0]
                    code = "access_denied" if error.status_code == 403 else "invalid_request_error"
                    headers = {
                        key.decode("latin-1"): value.decode("latin-1")
                        for key, value in (start or {}).get("headers", [])
                        if key.lower().startswith(b"x-")
                    }
                    replaced = True
                    await JSONResponse(
                        {"error": {"code": code, "type": code, "message": str(error)}},
                        status_code=error.status_code,
                        headers=headers,
                    )(scope, receive, send)
                    return
                body = message.get("body", b"")
                # The SDK commits SSE headers before calling the handler. Wait for
                # its first real event so validation can still return a client error.
                if message.get("more_body") and (not body or body.startswith(b":")):
                    return
                if start is not None:
                    await send(start)
                sent = True
            await send(message)

        try:
            await self.app(scope, receive, checked_send)
        finally:
            _client_errors.reset(token)


class DeskServerHost(ActivityAgentServerHost, ResponsesAgentServerHost):
    def __init__(self, **kwargs: Any) -> None:
        prefix = str(kwargs.get("prefix", "")).strip("/")
        self.responses_path = f"/{prefix}/responses" if prefix else "/responses"
        # Preserve the case/session across sequential previous_response_id turns.
        super().__init__(options=ResponsesServerOptions(steerable_conversations=True), **kwargs)


def card_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    kind = value.get("type", "")
    if kind == "TextBlock":
        return str(value.get("text") or "")
    if kind == "FactSet":
        return "\n".join(
            f"{fact.get('title', '')}: {fact.get('value', '')}" for fact in value.get("facts", [])
        )
    if kind == "Table":
        return "\n".join(
            " | ".join(card_text(cell) for cell in row.get("cells", []))
            for row in value.get("rows", [])
        )
    if kind == "Action.OpenUrl":
        return f"[{value.get('title', 'Open source')}]({value.get('url', '')})"
    if kind.startswith("Action."):
        return str(value.get("title") or "")
    parts = [
        card_text(child) for key in ("body", "items", "columns") for child in value.get(key, [])
    ]
    # Never serialize action data: it contains private state/confirmation tokens.
    actions = [card_text(action) for action in value.get("actions", [])]
    if any(actions):
        parts.append("Options: " + " | ".join(action for action in actions if action))
    return "\n".join(part for part in parts if part)


async def input_text(request: Mapping[str, Any], context: ResponseContext) -> str:
    if any(request.get(key) for key in ("instructions", "tools", "prompt", "structured_inputs")):
        raise EvaluationClientError(
            "Evaluation requests cannot override agent instructions or tools."
        )
    items = await context.get_input_items(resolve_references=False)
    if len(items) != 1:
        raise EvaluationClientError("Send one user text message per Responses evaluation turn.")
    item = items[0]
    if item.get("type") != "message" or item.get("role") != "user":
        raise EvaluationClientError("Only user text input is supported for Responses evaluations.")
    content = item.get("content")
    if (
        not isinstance(content, list)
        or not content
        or any(
            not isinstance(part, dict)
            or part.get("type") != "input_text"
            or not isinstance(part.get("text"), str)
            for part in content
        )
    ):
        raise EvaluationClientError("Only user text input is supported for Responses evaluations.")
    prompt = "\n".join(part["text"] for part in content).strip()
    if not prompt or len(prompt) > 8000:
        raise EvaluationClientError(
            "Evaluation input must contain between 1 and 8,000 text characters."
        )
    return prompt


async def evaluation_answer(
    runtime: Runtime, request: Mapping[str, Any], context: ResponseContext
) -> str:
    prompt = await input_text(request, context)
    with telemetry.turn():
        telemetry.route("responses_evaluation")
        async with runtime.responses_turn(
            context.conversation_chain_id, context.response_id
        ) as turn:
            action = await prepare_case_message(turn, prompt)
            if action:
                card, prompt = await dispatch(turn, action)
                if card:
                    return card_text(card)
            final = ""
            async for kind, value in runtime.agent.ask(turn, prompt):
                if kind == "final":
                    final = value
            if turn.outbox:
                return "\n\n".join(card_text(card) for card in turn.outbox)
            if not final:
                raise DeskError("The agent did not produce an evaluation answer.")
            missing = [source for source in turn.knowledge_sources if source.url not in final]
            if missing:
                final += "\n\nSources:\n" + "\n".join(
                    f"- [{source.number} - {source.title}]({source.url})" for source in missing
                )
            return final


def register_responses(host: ResponsesAgentServerHost, runtime: Runtime) -> None:
    host.add_middleware(EvaluationErrors, path=getattr(host, "responses_path", "/responses"))

    @host.response_handler
    async def on_response(
        request: Mapping[str, Any], context: ResponseContext, cancellation_signal: asyncio.Event
    ) -> TextResponse:
        if cancellation_signal.is_set() or context.shutdown.is_set():
            raise asyncio.CancelledError
        try:
            await input_text(request, context)
            await runtime.responses_principal(context.conversation_chain_id)
        except (EvaluationClientError, DeskAccessError) as exc:
            error = (
                exc
                if isinstance(exc, EvaluationClientError)
                else EvaluationClientError(str(exc), 403)
            )
            errors = _client_errors.get()
            if errors is not None:
                errors.append(error)
            raise error from None

        async def answer() -> str:
            work = asyncio.create_task(evaluation_answer(runtime, request, context))
            cancelled = asyncio.create_task(cancellation_signal.wait())
            shutdown = asyncio.create_task(context.shutdown.wait())
            tasks = (work, cancelled, shutdown)
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if cancellation_signal.is_set() or context.shutdown.is_set():
                    raise asyncio.CancelledError
                return await work
            except DeskError:
                raise
            except Exception as exc:
                logger.error("Responses evaluation failed (%s).", type(exc).__name__)
                raise DeskError("Service Desk evaluation is temporarily unavailable.") from None
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        return TextResponse(context, request, text=answer)
