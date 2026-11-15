"""Model tools use the same caller checks and configured write mode as card actions."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from copilot import Tool, ToolInvocation, ToolResult
from opentelemetry import trace
from pydantic import Field, ValidationError, model_validator

from service_desk import cards, telemetry
from service_desk.actions import Actions
from service_desk.feedback import FeedbackParams, FeedbackRating
from service_desk.models import (
    CaseOption,
    CaseProgress,
    DeskError,
    DraftRequest,
    IncidentNumber,
    KnowledgeSource,
    Model,
    Principal,
)
from service_desk.servicenow import SnowClient
from service_desk.state import State
from service_desk.toolbox import SkillCatalog, ToolboxError


def _changes_shared_work(step: str) -> bool:
    for action in re.finditer(
        r"\b(?:cancel|delete|remove|clear)\s+all\s+(?:\w+\s+){0,3}(?:documents|jobs)\b"
        r"|\b(?:empty|clear)\s+(?:the\s+)?(?:entire\s+|whole\s+)?print(?:er)?\s+queue\b",
        step,
        re.IGNORECASE,
    ):
        prohibition = re.search(
            r"(?:^|[.!?;\n])\s*[-*`_]*\s*"
            r"(?:do not|don['\u2019]t|never|avoid)\s+"
            r"(?:(?:use|using|choose|choosing|select|selecting|click|clicking)(?:\s+on)?\s+)?"
            r"[\"'`\u2018\u2019\u201c\u201d*_]*\s*$",
            step[: action.start()],
            re.IGNORECASE,
        )
        if not prohibition:
            return True
    return False


class ListParams(Model):
    page: int = Field(default=0, ge=0, le=1000)


class GetParams(Model):
    number: IncidentNumber


class SearchParams(Model):
    query: str = Field(
        min_length=2,
        max_length=120,
        description=(
            "A short contiguous article-title fragment matching the issue. "
            "This is literal title matching, not full-text or keyword-AND search. "
            "Start with the subject term; an empty multiword match is retried once "
            "using its first word. Users do not need to know exact article titles. "
            "Do not combine alternative procedures in one query."
        ),
    )


class SkillParams(Model):
    name: Literal["general-support"]
    start_new_case: bool = False


class StepParams(Model):
    title: str = Field(min_length=1, max_length=120)
    step: str = Field(min_length=1, max_length=2000)
    summary: str = Field(min_length=1, max_length=4000)
    interaction: Literal["outcome", "information"] = Field(
        default="outcome",
        description=(
            "information collects an observation or missing fact; outcome records whether "
            "one safe attempted action helped. Never use outcome labels as yes/no answers."
        ),
    )
    requested_fact: Literal["", "device"] = Field(
        default="",
        description="Set device when the information question asks for the device/printer name.",
    )

    @model_validator(mode="after")
    def fact_requires_information(self) -> StepParams:
        if self.requested_fact and self.interaction != "information":
            raise ValueError("A requested fact requires interaction=information.")
        return self


class OptionsParams(Model):
    title: str = Field(min_length=1, max_length=120)
    question: str = Field(min_length=1, max_length=1000)
    summary: str = Field(min_length=1, max_length=4000)
    options: list[CaseOption] = Field(min_length=2, max_length=3)

    @model_validator(mode="after")
    def unique_options(self) -> OptionsParams:
        if len({option.id for option in self.options}) != len(self.options):
            raise ValueError("Option identifiers must be unique.")
        if len({option.label.strip().casefold() for option in self.options}) != len(self.options):
            raise ValueError("Option labels must be distinct.")
        if any(not option.label.strip() for option in self.options):
            raise ValueError("Option labels must not be blank.")
        return self


@dataclass
class ToolContext:
    principal: Principal
    snow: SnowClient
    state: State
    actions: Actions
    toolbox: SkillCatalog
    call_id: str
    outbox: list[cards.Card] = field(default_factory=list)
    portal_path: str = "/sp"
    capture_feedback: Callable[[FeedbackRating], None] | None = None
    feedback_recorded: bool = False
    knowledge_searched: bool = False
    knowledge_sources: list[KnowledgeSource] = field(default_factory=list)
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    selection_text: str = ""

    @property
    def portal_url(self) -> str:
        return self.snow.url + self.portal_path

    @property
    def case_key(self) -> str:
        return self.principal.scope + ":case"

    async def active_case(self) -> CaseProgress | None:
        item = await self.state.get(self.case_key)
        if not item or not item.value:
            return None
        progress = CaseProgress.model_validate(item.value)
        if progress.skill_name and (
            progress.skill_name != "general-support" or item.value.get("workflow_version", 0) < 1
        ):
            progress = progress.model_copy(
                update={
                    "workflow_version": 1,
                    "skill_name": "general-support",
                    "skill_content": "",
                    "skill_digest": "",
                    "step_token": uuid.uuid4().hex,
                    "options": [],
                }
            )
            await self.state.replace(self.case_key, progress.model_dump(), item.etag)
        return progress

    async def save_case(self, progress: CaseProgress) -> None:
        item = await self.state.get(self.case_key)
        if item:
            await self.state.replace(self.case_key, progress.model_dump(), item.etag)
        else:
            await self.state.create(self.case_key, progress.model_dump())

    async def incident_form(
        self, request: DraftRequest | None = None, *, prefill_case: bool = False
    ) -> cards.Card:
        if not self.snow.policy.allow_create:
            raise DeskError("Incident creation is not enabled for this ServiceNow instance.")
        progress = await self.active_case() if prefill_case else None
        if progress and progress.device and (request is None or not request.device):
            request = (request or DraftRequest(operation="create")).model_copy(
                update={"device": progress.device}
            )
        classifications = await self.snow.incident_classifications()
        if request and (request.category or request.subcategory):
            classification = request.category + (
                ":" + request.subcategory if request.subcategory else ""
            )
            if classification not in classifications:
                raise DeskError(
                    "Choose a current category and subcategory from get_incident_form_options."
                )
        return cards.intake(
            request=request,
            classifications=classifications,
            require_confirmation=self.actions.require_confirmation,
            scope_token=self.principal.scope,
        )


def _tool(
    name: str,
    description: str,
    params: type[Model],
    handler: Callable[[Any], Awaitable[Any]],
    *,
    terminal: bool = False,
) -> Tool:
    callback_scope = telemetry.callback_scope()

    async def invoke(invocation: ToolInvocation) -> ToolResult:
        with callback_scope(), telemetry.operation("tool", **{"desk.tool": name}):
            telemetry.count("tool_calls")
            return await run(invocation)

    async def run(invocation: ToolInvocation) -> ToolResult:
        try:
            parsed = params.model_validate(invocation.arguments or {})
            result = await handler(parsed)
            return ToolResult(text_result_for_llm=json.dumps(result), result_type="success")
        except ValidationError as exc:
            telemetry.count("tool_validation_failures")
            telemetry.failed(trace.get_current_span(), exc)
            trace.get_current_span().set_attribute("desk.result", "invalid_input")
            return ToolResult(
                text_result_for_llm="Invalid tool input. Use only the advertised fields.",
                result_type="failure",
            )
        except (DeskError, ToolboxError) as exc:
            telemetry.count("tool_failures")
            telemetry.failed(trace.get_current_span(), exc)
            return ToolResult(text_result_for_llm=str(exc), result_type="failure")

    return Tool(
        name=name,
        description=description,
        handler=invoke,
        parameters=params.model_json_schema(),
        skip_permission=True,
        defer="never",
        is_terminal=terminal,
    )


def build_tools(context: ToolContext) -> list[Tool]:
    async def form_options(_params: Model) -> Any:
        if not context.snow.policy.allow_create:
            raise DeskError("Incident creation is not enabled for this ServiceNow instance.")
        classifications = await context.snow.incident_classifications()
        return {
            "classifications": [
                {
                    "category": key.partition(":")[0],
                    "subcategory": key.partition(":")[2],
                    "label": label,
                }
                for key, label in classifications.items()
            ],
            "impact": {
                "3": "Low - one person",
                "2": "Medium - team",
                "1": "High - widespread",
            },
            "urgency": {
                "3": "Low - can continue working",
                "2": "Medium - workaround available",
                "1": "High - blocked, no workaround",
            },
        }

    async def list_incidents(params: ListParams) -> Any:
        items = await context.snow.list_incidents(context.principal, params.page)
        context.outbox.append(cards.incidents(items, params.page))
        return [item.model_dump(exclude={"sys_id", "caller_id", "version"}) for item in items]

    async def get_incident(params: GetParams) -> Any:
        item = await context.snow.get_incident(context.principal, params.number)
        context.outbox.append(
            cards.detail(
                item,
                context.snow.policy,
                context.portal_url,
                require_confirmation=context.actions.require_confirmation,
                scope_token=context.principal.scope,
            )
        )
        return item.model_dump(exclude={"sys_id", "caller_id", "version"})

    async def search_incidents(params: IncidentSearchParams) -> Any:
        items = await context.snow.list_incidents(
            context.principal, params.page, query=params.query
        )
        context.outbox.append(cards.incidents(items, params.page, query=params.query))
        return [item.model_dump(exclude={"sys_id", "caller_id", "version"}) for item in items]

    async def prepare(params: DraftRequest) -> Any:
        if params.operation == "create":
            context.outbox.append(await context.incident_form(params, prefill_case=True))
            return {
                "status": "intake_required",
                "message": "The prefilled incident form is ready. Wait for its submission.",
            }
        source = "\0".join((context.request_id, params.operation, params.incident_number or ""))
        action_id = hashlib.sha256(source.encode()).hexdigest()[:32]
        draft = await context.actions.submit(context.principal, params, action_id)
        context.outbox.append(
            cards.receipt(draft, context.portal_url)
            if draft.status == "succeeded"
            else cards.review(draft)
        )
        return {
            "status": "succeeded" if draft.status == "succeeded" else "review_required",
            "message": (
                "ServiceNow confirmed this change; its receipt is displayed."
                if draft.status == "succeeded"
                else "A review card is ready. No write was made."
            ),
        }

    async def search(params: SearchParams) -> Any:
        context.knowledge_searched = True
        context.knowledge_sources = []
        progress = await context.active_case() or CaseProgress()
        try:
            results = await context.snow.search_knowledge(params.query)
            words = params.query.split()
            if not results and len(words) > 1 and len(words[0]) >= 2:
                telemetry.count("knowledge_query_refinements")
                results = await context.snow.search_knowledge(words[0])
        except DeskError:
            await context.save_case(
                progress.model_copy(
                    update={"knowledge_status": "unavailable", "knowledge_sources": []}
                )
            )
            raise
        sources = [
            KnowledgeSource(number=article.number, title=article.title, url=article.url)
            for article in results
        ]
        context.knowledge_sources = sources
        await context.save_case(
            progress.model_copy(
                update={
                    "knowledge_status": "available" if results else "not_found",
                    "knowledge_sources": sources,
                }
            )
        )
        return [article.model_dump() for article in results]

    async def load_skill(params: SkillParams) -> Any:
        existing = await context.active_case()
        if existing and existing.skill_content and not params.start_new_case:
            if existing.skill_name != params.name:
                raise DeskError("Finish or reset the current case before starting another skill.")
            return {
                "name": existing.skill_name,
                "instructions": existing.skill_content,
                "summary": existing.summary,
                "previous_step": existing.step,
                "outcome": existing.outcome,
                "digest": existing.skill_digest,
                "knowledge_status": existing.knowledge_status,
                "options": [option.model_dump() for option in existing.options],
                "selected_option": (
                    existing.selected_option.model_dump() if existing.selected_option else None
                ),
            }
        skill = await context.toolbox.load_skill(params.name, context.call_id)
        progress = existing if existing and not params.start_new_case else CaseProgress()
        updated = progress.model_copy(
            update={
                "skill_name": skill.name,
                "skill_digest": skill.digest,
                "skill_content": skill.content,
                "knowledge_status": "unchecked",
                "knowledge_sources": [],
            }
        )
        await context.save_case(updated)
        return {
            "name": skill.name,
            "instructions": skill.content,
            "digest": skill.digest,
            "summary": updated.summary,
            "selected_option": (
                updated.selected_option.model_dump() if updated.selected_option else None
            ),
        }

    async def show_step(params: StepParams) -> Any:
        if params.interaction == "outcome" and re.search(
            r"\b(?:that worked|still not working)\b", params.step, re.IGNORECASE
        ):
            raise DeskError(
                "The card supplies outcome labels. Do not repeat or redefine them in the step. "
                "Use interaction=information or show_case_options for diagnostic observations "
                "and yes/no answers; outcome means the attempted action helped or did not help."
            )
        if _changes_shared_work(params.step):
            raise DeskError(
                "Do not cancel or clear shared work. Limit any supported action to the "
                "user's own individual item; otherwise collect an observation or escalate."
            )
        progress = await context.active_case() or CaseProgress()
        if params.interaction == "outcome" and not progress.skill_name:
            raise DeskError("Load the relevant Toolbox case skill before offering a managed step.")
        if progress.options:
            raise DeskError("Wait for the user's choice before offering the next step.")
        if params.interaction == "outcome" and progress.knowledge_status == "unchecked":
            raise DeskError(
                "Search ServiceNow knowledge for this issue before offering troubleshooting "
                "instructions. If unavailable, explicitly label the step as general guidance."
            )
        updated = progress.model_copy(
            update={
                "title": params.title,
                "summary": params.summary,
                "step": params.step,
                "step_token": uuid.uuid4().hex,
                "outcome": "",
                "interaction": params.interaction,
                "requested_fact": params.requested_fact,
            }
        )
        await context.save_case(updated)
        if params.interaction == "information":
            context.outbox.append(
                cards.case_question(params.title, params.step, updated.step_token)
            )
        else:
            source = (
                "; ".join(f"{item.number}: {item.title}" for item in progress.knowledge_sources)
                if progress.knowledge_status == "available"
                else "General guidance (no matching published article)"
                if progress.knowledge_status == "not_found"
                else "General guidance (ServiceNow knowledge unavailable)"
            )
            context.outbox.append(
                cards.troubleshooting(
                    params.title,
                    params.step,
                    source,
                    updated.step_token,
                    allow_create=context.snow.policy.allow_create,
                    sources=progress.knowledge_sources,
                )
            )
        return {"status": "step_displayed"}

    async def show_options(params: OptionsParams) -> Any:
        progress = await context.active_case() or CaseProgress()
        updated = progress.model_copy(
            update={
                "title": params.title,
                "summary": params.summary,
                "step": params.question,
                "step_token": uuid.uuid4().hex,
                "outcome": "",
                "options": params.options,
                "selected_option": None,
                "interaction": "choice",
                "requested_fact": "",
            }
        )
        await context.save_case(updated)
        context.outbox.append(
            cards.case_options(params.title, params.question, params.options, updated.step_token)
        )
        return {"status": "options_displayed", "message": "Wait for the user's selection."}

    async def record_feedback(params: FeedbackParams) -> Any:
        if not context.feedback_recorded:
            if context.capture_feedback is None:
                raise DeskError("Feedback capture is unavailable. Please try again later.")
            context.capture_feedback(params.rating)
            context.feedback_recorded = True
        return {
            "status": "received",
            "message": "Feedback received; no ticket or case was changed.",
        }

    return [
        _tool(
            "search_my_incidents",
            "Find my incidents by a short issue-title fragment without paging through unrelated "
            "tickets. Display matching caller-owned incidents, including closed ones.",
            IncidentSearchParams,
            search_incidents,
        ),
        _tool(
            "record_user_feedback",
            "Record feedback about the assistant, its responses/cards, or support experience. "
            "Not for issue symptoms or troubleshooting outcomes. Classify the rating only; "
            "the host captures the actual CURRENT user message, not model-written text. "
            "Does not post a ServiceNow comment or advance a case.",
            FeedbackParams,
            record_feedback,
        ),
        _tool(
            "list_my_incidents",
            "List my incidents and display the incident list card.",
            ListParams,
            list_incidents,
        ),
        _tool(
            "get_my_incident",
            "Read an owned incident and display its detail card.",
            GetParams,
            get_incident,
        ),
        _tool(
            "get_incident_form_options",
            "Read current incident categories/subcategories and impact/urgency meanings before "
            "prefilling a new incident form. Use only returned classification combinations. "
            "This is read-only and does not create an incident.",
            Model,
            form_options,
        ),
        _tool(
            "prepare_incident_change",
            "For create, display one prefilled incident form and wait for the user's submission. "
            "First read get_incident_form_options. Include known issue details and attempted "
            "steps, a valid category/subcategory, and context-based impact/urgency suggestions. "
            "Unknown facts must remain blank; all prefilled choices remain editable. "
            "For an explicitly requested comment, resolution, or reopening, use the configured "
            "write mode: review first when required, or submit directly when disabled. "
            "Never call this for hypothetical changes or without the user's request.",
            DraftRequest,
            prepare,
            terminal=True,
        ),
        _tool(
            "search_approved_knowledge",
            "Search published, active ServiceNow knowledge across ALL bases BEFORE answering "
            "support questions or giving troubleshooting instructions. No application KB "
            "allowlist is applied; the integration account's API permissions still apply. "
            "Display actual source links; cite only returned articles. Articles may be old "
            "demo content, not evidence of current outages or tenant-specific settings.",
            SearchParams,
            search,
        ),
        _tool(
            "load_case_skill",
            "Load general-support, the sole generic support workflow. "
            "For an explicitly different issue, start_new_case=true replaces the old "
            "troubleshooting case, not any incident or pending ticket review.",
            SkillParams,
            load_skill,
        ),
        _tool(
            "show_case_options",
            "Display two or three clickable choices for ANY support decision, including "
            "ticket follow-up versus triage and knowledge-grounded next actions. "
            "No skill is required just to offer choices. Use this instead of asking users "
            "to reply 1, 2, or 3. Save accurate context and wait for a selection. "
            "Selection does not authorize or execute a ticket change.",
            OptionsParams,
            show_options,
            terminal=True,
        ),
        _tool(
            "show_case_step",
            "Save context and display one question or troubleshooting check. "
            "Use interaction=information for missing facts: a text field with Continue / "
            "I don't know. Set requested_fact=device when asking for a device/printer name. "
            "Diagnostic observations and yes/no answers are information, not outcomes. "
            "Use interaction=outcome only for a safe action the user can try: "
            "That worked / Still not working. Outcome checks require a loaded skill "
            "and an approved-knowledge search attempt first. The card supplies button labels; "
            "do not repeat or redefine them in step text. Never clear or cancel shared work.",
            StepParams,
            show_step,
            terminal=True,
        ),
    ]


class IncidentSearchParams(ListParams):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="A short incident-title fragment matching the user's issue.",
    )
