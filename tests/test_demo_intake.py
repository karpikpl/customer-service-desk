from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import pytest
from copilot import ToolInvocation
from pydantic import ValidationError

from service_desk import cards
from service_desk.actions import Actions
from service_desk.activities import CardAction, dispatch
from service_desk.commands import Command, run_data_command
from service_desk.models import CaseProgress, DeskError, DraftRequest
from service_desk.tools import ToolContext, build_tools


def create_request(**changes):
    return DraftRequest(
        **{
            "operation": "create",
            "short_description": "Printer is offline",
            "description": "One print failed.",
            "category": "hardware",
            "impact": "2",
            "urgency": "1",
            "reported_location": "Floor 2",
            "device": "Printer A",
            "business_impact": "Team cannot print shipping labels.",
            "attempted_steps": "Checked the selected queue.",
            **changes,
        }
    )


@pytest.mark.parametrize("allow_comments", [False, True])
async def test_richer_payload_uses_choices_and_keeps_context_out_of_reference_fields(
    snow, memory, principal, requests, allow_comments
):
    snow.policy = snow.policy.model_copy(update={"allow_comments": allow_comments})
    draft = await Actions(snow, memory).prepare(principal, create_request())
    expected = {
        "caller_id": principal.caller_id,
        "short_description": "Printer is offline",
        "description": (
            "One print failed.\n\nReported location: Floor 2\n\nDevice / printer: Printer A"
            "\n\nBusiness impact: Team cannot print shipping labels."
            "\n\nAlready tried: Checked the selected queue."
        ),
        "category": "hardware",
        "impact": "2",
        "urgency": "1",
        "contact_type": "virtual_agent",
    }
    if allow_comments:
        expected["comments"] = (
            f"Submitted by Teams user: {principal.object_id} via Service Desk.\n\n"
            + expected["description"]
        )
        assert cards.escaped(expected["comments"], limit=4500) in [
            item.get("text") for item in cards.review(draft)["body"]
        ]
    assert draft.payload == expected
    assert all(request.method == "GET" for request in requests)
    await Actions(snow, memory).confirm(principal, draft.id)
    assert len([request for request in requests if request.url.path.endswith("/sys_choice")]) == 1
    assert json.loads(
        next(request.content for request in requests if request.method == "POST")
    ) == (draft.payload)


@pytest.mark.parametrize(
    "changes",
    [
        {"category": "invented"},
        {"category": "hardware", "subcategory": "email"},
        {"category": "hardware", "subcategory": "printer"},
        {"category": "", "subcategory": "email"},
        {"impact": "2", "urgency": ""},
        {"description": "x" * 4000},
    ],
)
async def test_invalid_or_overlong_intake_is_not_written(
    snow, memory, principal, requests, changes
):
    with pytest.raises(DeskError):
        await Actions(snow, memory).prepare(principal, create_request(**changes))
    assert all(request.method == "GET" for request in requests)


async def test_valid_dependent_subcategory(snow, memory, principal):
    draft = await Actions(snow, memory).prepare(
        principal, create_request(category="software", subcategory="email")
    )
    assert draft.payload["subcategory"] == "email"


@pytest.mark.parametrize("field,value", [("impact", "0"), ("urgency", "high"), ("priority", "1")])
def test_intake_rejects_arbitrary_priority_and_invalid_levels(field, value):
    with pytest.raises(ValidationError):
        create_request(**{field: value})


@pytest.mark.parametrize("require_confirmation", [True, False])
async def test_form_is_prefilled_and_submit_mode_matches_configuration(
    snow, memory, principal, requests, require_confirmation
):
    actions = Actions(snow, memory, require_confirmation=require_confirmation)
    context = ToolContext(principal, snow, memory, actions, Mock(), "call")
    tool = next(t for t in build_tools(context) if t.name == "prepare_incident_change")
    result = await tool.handler(ToolInvocation(arguments=create_request().model_dump()))
    assert result.result_type == "success"
    assert tool.is_terminal
    form = context.outbox[-1]
    assert form["actions"][0]["title"] == (
        "Review incident" if require_confirmation else "Create incident"
    )
    assert next(item for item in form["body"] if item.get("id") == "title")["value"] == (
        "Printer is offline"
    )
    classification = next(item for item in form["body"] if item.get("id") == "classification")
    assert classification["value"] == "hardware"
    assert classification["label"] == "Category / subcategory (suggested - review)"
    levels = next(
        item
        for item in form["body"]
        if item.get("type") == "ColumnSet" and item["columns"][0]["items"][0].get("id") == "impact"
    )
    impact, urgency = [column["items"][0] for column in levels["columns"]]
    assert (impact["value"], urgency["value"]) == ("2", "1")
    assert impact["label"] == "Impact (suggested - review)"
    assert urgency["label"] == "Urgency (suggested - review)"
    additional = next(item for item in form["body"] if item.get("id") == "incident-context")
    assert additional["isVisible"]
    assert {item["id"]: item["value"] for item in additional["items"]} == {
        "reported_location": "Floor 2",
        "device": "Printer A",
        "business_impact": "Team cannot print shipping labels.",
        "attempted_steps": "Checked the selected queue.",
    }
    assert all(request.method == "GET" for request in requests)
    action_data = {
        **form["actions"][0]["data"],
        "title": "Printer is offline",
        "description": "One print failed.",
        "classification": "hardware",
        "impact": "2",
        "urgency": "1",
        "reported_location": "Floor 2",
    }
    card, _ = await dispatch(context, CardAction.model_validate(action_data))
    assert card["body"][1]["text"] == (
        "Review your change" if require_confirmation else "Change confirmed"
    )
    assert len([request for request in requests if request.method == "POST"]) == (
        0 if require_confirmation else 1
    )
    again, _ = await dispatch(context, CardAction.model_validate(action_data))
    assert again == card
    assert len([request for request in requests if request.method == "POST"]) == (
        0 if require_confirmation else 1
    )


async def test_incident_form_options_are_current_read_only_choices(
    snow, memory, principal, requests
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    tool = next(t for t in build_tools(context) if t.name == "get_incident_form_options")
    result = await tool.handler(ToolInvocation(arguments={}))
    assert result.result_type == "success"
    options = json.loads(result.text_result_for_llm)
    assert options["classifications"] == [
        {"category": "hardware", "subcategory": "", "label": "Hardware"},
        {"category": "software", "subcategory": "", "label": "Software"},
        {"category": "software", "subcategory": "email", "label": "Software / Email"},
    ]
    assert options["impact"]["2"] == "Medium - team"
    assert options["urgency"]["1"] == "High - blocked, no workaround"
    assert context.outbox == []
    assert all(request.method == "GET" for request in requests)


@pytest.mark.parametrize(
    "changes", [{"category": "invented"}, {"category": "hardware", "subcategory": "email"}]
)
async def test_model_cannot_prefill_an_unavailable_classification(
    snow, memory, principal, requests, changes
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    tool = next(t for t in build_tools(context) if t.name == "prepare_incident_change")
    result = await tool.handler(ToolInvocation(arguments=create_request(**changes).model_dump()))
    assert result.result_type == "failure"
    assert "get_incident_form_options" in result.text_result_for_llm
    assert context.outbox == []
    assert all(request.method == "GET" for request in requests)


@pytest.mark.parametrize("verb", ["intake", "case_intake"])
async def test_case_intake_preserves_context_for_model_prefilling(
    snow, memory, principal, requests, verb
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    await context.save_case(
        CaseProgress(
            summary="Keyboard Esc key fails. One employee affected. External keyboard works.",
            step="Tried another USB port; the Esc key still does not work.",
            step_token="c" * 32,
        )
    )
    card, prompt = await dispatch(
        context, CardAction(verb=verb, case_token="c" * 32 if verb == "case_intake" else "")
    )
    assert card is None
    assert "get_incident_form_options" in prompt
    assert "Keyboard Esc key fails" in prompt
    assert "another USB port" in prompt
    assert "Display the form; do not submit it." in prompt
    assert context.outbox == []
    assert requests == []


async def test_case_intake_rejects_stale_context(snow, memory, principal):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    await context.save_case(CaseProgress(step_token="c" * 32))
    with pytest.raises(DeskError, match="outdated"):
        await dispatch(context, CardAction(verb="case_intake", case_token="d" * 32))


async def test_prefill_leaves_unknown_facts_blank(snow, memory, principal):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    form = await context.incident_form(
        DraftRequest(operation="create", short_description="Keyboard issue")
    )
    assert "suggested - review" not in json.dumps(form)
    additional = next(item for item in form["body"] if item.get("id") == "incident-context")
    assert not additional["isVisible"]
    assert all(item["value"] == "" for item in additional["items"])


@pytest.mark.parametrize(
    "verb,answer,expected",
    [
        ("case_answer", "Office Printer FR123123", "Office Printer FR123123"),
        ("case_unknown", "", ""),
        ("case_answer", "I don't know", ""),
    ],
)
async def test_device_answer_survives_turns_and_prefills_the_dedicated_intake_field(
    snow, memory, principal, requests, verb, answer, expected
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    tool = next(tool for tool in build_tools(context) if tool.name == "show_case_step")
    result = await tool.handler(
        ToolInvocation(
            arguments={
                "title": "Printing",
                "step": "What is the printer name?",
                "summary": "Printing fails",
                "interaction": "information",
                "requested_fact": "device",
            }
        )
    )
    assert result.result_type == "success"
    saved = await context.active_case()
    await dispatch(
        context,
        CardAction(verb=verb, case_token=saved.step_token, case_answer=answer),
    )
    restarted = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "next-call")
    request = DraftRequest(operation="create", short_description="Printing fails")
    prepare = next(
        tool for tool in build_tools(restarted) if tool.name == "prepare_incident_change"
    )
    result = await prepare.handler(ToolInvocation(arguments=request.model_dump()))
    assert result.result_type == "success"
    form = restarted.outbox[-1]
    additional = next(item for item in form["body"] if item.get("id") == "incident-context")
    device = next(item for item in additional["items"] if item["id"] == "device")
    assert device["value"] == expected
    assert (await restarted.active_case()).requested_fact == ""
    overridden = await restarted.incident_form(request.model_copy(update={"device": "Printer B"}))
    assert "Printer B" in json.dumps(overridden)
    edited = await restarted.incident_form(request)
    edited_context = next(item for item in edited["body"] if item.get("id") == "incident-context")
    assert next(item for item in edited_context["items"] if item["id"] == "device")["value"] == ""
    assert all(request.method == "GET" for request in requests)


async def test_direct_submissions_are_claimed_once_and_changed_replay_is_rejected(
    snow, memory, principal, requests
):
    actions = Actions(snow, memory, require_confirmation=False)
    request = create_request()
    await asyncio.gather(
        actions.submit(principal, request, "f" * 32),
        actions.submit(principal, request, "f" * 32),
        return_exceptions=True,
    )
    assert len([request for request in requests if request.method == "POST"]) == 1
    with pytest.raises(DeskError, match="different data"):
        await actions.submit(
            principal, request.model_copy(update={"short_description": "Different"}), "f" * 32
        )


async def test_direct_comment_tool_replay_has_one_attributed_write(
    snow, memory, principal, requests
):
    actions = Actions(snow, memory, require_confirmation=False)
    context = ToolContext(principal, snow, memory, actions, Mock(), "call", request_id="activity-1")
    arguments = {
        "operation": "comment",
        "incident_number": "INC0012345",
        "comment": "The test still fails.",
    }
    for _ in range(2):
        tool = next(t for t in build_tools(context) if t.name == "prepare_incident_change")
        result = await tool.handler(ToolInvocation(arguments=arguments))
        assert result.result_type == "success"
        assert json.loads(result.text_result_for_llm)["status"] == "succeeded"
    writes = [request for request in requests if request.method == "PATCH"]
    assert len(writes) == 1
    assert json.loads(writes[0].content)["comments"].endswith("The test still fails.")
    assert "Submitted by" in json.loads(writes[0].content)["comments"]


@pytest.mark.parametrize("scope_token", ["", "b" * 64])
async def test_direct_mode_rejects_legacy_and_cross_conversation_forms(
    snow, memory, principal, requests, scope_token
):
    context = ToolContext(
        principal, snow, memory, Actions(snow, memory, require_confirmation=False), Mock(), "call"
    )
    with pytest.raises(DeskError):
        await dispatch(
            context,
            CardAction(
                verb="prepare_comment",
                action_id="f" * 32,
                scope_token=scope_token,
                incident="INC0012345",
                comment="Test",
            ),
        )
    assert not requests


async def test_known_incident_command_bypasses_intake_and_creation_policy(
    snow, memory, principal, requests
):
    snow.policy = snow.policy.model_copy(update={"allow_create": False})
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    card = await run_data_command(Command("incident", "inc0012345"), context)
    assert card["body"][1]["text"] == "INC0012345"
    assert len(requests) == 1
    assert requests[0].url.params["sysparm_query"].endswith(f"caller_id={principal.caller_id}")


async def test_incident_search_stays_owned_and_preserves_pagination(
    snow, memory, principal, requests, record
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    card = await run_data_command(Command("incidents", "printer"), context)
    assert "Search: printer" in str(card)
    assert requests[-1].url.params["sysparm_query"] == (
        f"caller_id={principal.caller_id}^short_descriptionLIKEprinter^ORDERBYDESCsys_updated_on"
    )
    items = [snow._incident(record, principal)] * 5
    next_page = cards.incidents(items, 0, query="printer")["actions"][-1]
    assert next_page["data"]["incident_query"] == "printer"
    await dispatch(context, CardAction.model_validate(next_page["data"]))
    assert requests[-1].url.params["sysparm_offset"] == "5"
    assert "^short_descriptionLIKEprinter^" in requests[-1].url.params["sysparm_query"]


@pytest.mark.parametrize("query", ["printer^ORcaller_idISNOTEMPTY", "x\n", "../incident/"])
async def test_incident_search_rejects_encoded_queries_before_http(
    snow, principal, requests, query
):
    with pytest.raises(DeskError):
        await snow.list_incidents(principal, query=query)
    assert not requests
