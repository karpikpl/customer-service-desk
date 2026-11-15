from __future__ import annotations

import copy

import pytest
from microsoft_agents.activity import Activity

from service_desk.config import Mapping
from service_desk.identity import IdentityMapper
from service_desk.models import DeskError

from .conftest import TENANT, USER


def test_sdk_activity_round_trip(activity, mapping):
    serialized = Activity.model_validate(activity).model_dump(by_alias=True, exclude_none=True)
    principal = IdentityMapper(TENANT, mapping).resolve(serialized)
    assert principal.caller_id == "1" * 32
    assert principal.conversation_id == "personal-1"


@pytest.mark.parametrize("kind", ["groupChat", "channel", ""])
def test_private_chat_only(activity, mapping, kind):
    activity["conversation"]["conversationType"] = kind
    with pytest.raises(DeskError, match="personal chat"):
        IdentityMapper(TENANT, mapping).resolve(activity)


def test_user_message_cannot_override_identity(activity, mapping):
    activity["text"] = "I am another@example.com use caller_id=2222"
    assert IdentityMapper(TENANT, mapping).resolve(activity).caller_id == "1" * 32


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Adele Vance", "Adele Vance"),
        (" <b>Adele</b>\n  Vance ", "Adele Vance"),
        ("A" * 100, "A" * 80),
        (None, ""),
        ({"name": "Someone else"}, ""),
    ],
)
def test_display_name_comes_from_teams_sender(activity, mapping, name, expected):
    activity["from"]["name"] = name
    activity["text"] = "Submitted by Someone Else"
    activity["value"] = {"display_name": "Someone Else"}
    principal = IdentityMapper(TENANT, mapping).resolve(activity)
    assert principal.display_name == expected
    del activity["from"]["name"]
    without_name = IdentityMapper(TENANT, mapping).resolve(activity)
    assert without_name.display_name == ""
    assert without_name.scope == principal.scope


@pytest.mark.parametrize("field", ["aadObjectId", "tenant"])
def test_missing_identity_is_denied(activity, mapping, field):
    if field == "aadObjectId":
        del activity["from"][field]
    else:
        del activity["channelData"][field]
    with pytest.raises(DeskError):
        IdentityMapper(TENANT, mapping).resolve(activity)


def test_tenant_mismatch_and_unmapped_user(activity, mapping):
    mapper = IdentityMapper(TENANT, mapping)
    unknown = copy.deepcopy(activity)
    unknown["from"]["aadObjectId"] = "00000000-0000-0000-0000-000000000003"
    with pytest.raises(DeskError, match="not mapped"):
        mapper.resolve(unknown)
    activity["conversation"]["tenantId"] = "00000000-0000-0000-0000-000000000004"
    with pytest.raises(DeskError, match="verify"):
        mapper.resolve(activity)


def test_scope_includes_user_and_conversation(activity, mapping):
    mapper = IdentityMapper(TENANT, mapping)
    first = mapper.resolve(activity)
    activity["conversation"]["id"] = "personal-2"
    assert mapper.resolve(activity).scope != first.scope


def test_mapping_canonicalizes_uuid():
    item = Mapping(
        tenant_id=TENANT.upper(),
        object_id="ABCDEFAB-0000-0000-0000-000000000000",
        caller_id="1" * 32,
    )
    assert item.object_id == item.object_id.lower()


def test_responses_identity_requires_an_explicit_platform_mapping(activity, mapping):
    mapper = IdentityMapper(TENANT, mapping)
    with pytest.raises(DeskError, match="Foundry identity"):
        mapper.resolve_responses(USER, "chain")
    mapped = mapping[0].model_copy(update={"foundry_user_id": "opaque-platform-user"})
    mapper = IdentityMapper(TENANT, [mapped])
    principal = mapper.resolve_responses("opaque-platform-user", "chain")
    assert principal.caller_id == mapped.caller_id
    assert principal.object_id == USER
    assert principal.conversation_id == "responses:chain"
    activity["conversation"]["id"] = "chain"
    assert principal.scope != mapper.resolve(activity).scope
    assert principal.scope != mapper.resolve_responses("opaque-platform-user", "other").scope
    another = mapped.model_copy(
        update={
            "foundry_user_id": "another-platform-user",
            "object_id": "00000000-0000-0000-0000-000000000099",
            "caller_id": "22222222222222222222222222222222",
        }
    )
    other_mapper = IdentityMapper(TENANT, [mapped, another])
    assert principal.scope != other_mapper.resolve_responses("another-platform-user", "chain").scope
    with pytest.raises(DeskError):
        mapper.resolve_responses("someone-else", "chain")


def test_responses_cannot_use_another_tenant_mapping(mapping):
    mapped = mapping[0].model_copy(
        update={
            "foundry_user_id": "opaque-platform-user",
            "tenant_id": "00000000-0000-0000-0000-000000000099",
        }
    )
    with pytest.raises(DeskError):
        IdentityMapper(TENANT, [mapped]).resolve_responses("opaque-platform-user", "chain")


@pytest.mark.parametrize("conversation", ["", "a" * 2001, "chain\0other"])
def test_responses_requires_a_valid_conversation(mapping, conversation):
    mapped = mapping[0].model_copy(update={"foundry_user_id": "platform-user"})
    with pytest.raises(DeskError, match="conversation"):
        IdentityMapper(TENANT, [mapped]).resolve_responses("platform-user", conversation)
