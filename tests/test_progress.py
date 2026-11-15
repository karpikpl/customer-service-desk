from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from microsoft_agents.activity import Activity, ResourceResponse

from service_desk import cards
from service_desk.actions import Actions
from service_desk.main import deliver
from service_desk.models import DeskError
from service_desk.progress import TeamsProgress
from service_desk.tools import ToolContext

from .test_main import compose


@pytest.fixture
def turn(monkeypatch, activity):
    activity["id"] = "user-message"
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr("service_desk.progress.monotonic", lambda: clock.now)
    return SimpleNamespace(
        activity=Activity.model_validate(activity),
        clock=clock,
        send_activity=AsyncMock(return_value=ResourceResponse(id="stream-1")),
    )


async def test_progress_updates_share_a_stream_and_finalize_as_one_card(turn):
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    turn.clock.now = 2
    await progress.update("Preparing the next step...")
    turn.clock.now = 4
    card = cards.incidents([], 0)
    assert await deliver(turn, card, progress=progress) == "stream-1"
    messages = [call.args[0] for call in turn.send_activity.call_args_list]
    assert [message.type for message in messages] == ["typing", "typing", "message"]
    assert all(message.reply_to_id == "user-message" for message in messages)
    assert all(message.id is None for message in messages)
    assert messages[0].model_dump(by_alias=True, exclude_none=True)["entities"] == [
        {"type": "streaminfo", "streamType": "informative", "streamSequence": 1}
    ]
    assert messages[1].model_dump(by_alias=True, exclude_none=True)["entities"] == [
        {
            "type": "streaminfo",
            "streamType": "informative",
            "streamSequence": 2,
            "streamId": "stream-1",
        }
    ]
    final = messages[-1]
    assert final.model_dump(by_alias=True, exclude_none=True)["entities"][0] == {
        "type": "streaminfo",
        "streamType": "final",
        "streamId": "stream-1",
    }
    assert final.text is None
    assert final.attachments[0].content == card
    assert final.channel_data["feedbackLoop"] == {"type": "default"}
    await progress.update("Must not reopen the stream")
    assert turn.send_activity.await_count == 3


async def test_progress_throttles_and_deduplicates_without_delaying_tool_events(turn):
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    await progress.update("Checking your incidents...")
    turn.clock.now = 0.5
    await progress.update("Preparing the next step...")
    turn.send_activity.assert_awaited_once()
    turn.clock.now = 1.1
    await progress.update("Preparing the next step...")
    assert turn.send_activity.await_count == 2
    assert (
        turn.send_activity.call_args.args[0].entities[0].model_dump(by_alias=True)["streamSequence"]
        == 2
    )


async def test_final_response_observes_stream_rate_limit(monkeypatch, turn):
    sleep = AsyncMock()
    monkeypatch.setattr("service_desk.progress.asyncio.sleep", sleep)
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    turn.clock.now = 0.25
    await progress.send_final(Activity(type="message", text="Done"))
    sleep.assert_awaited_once_with(0.75)


@pytest.mark.parametrize(
    "change",
    [
        {"channelId": "webchat"},
        {"conversation": {"id": "group", "conversationType": "groupChat"}},
        {"type": "invoke"},
        {"value": {"verb": "case_option"}},
        {"id": None},
    ],
)
async def test_unsupported_activities_keep_normal_delivery(turn, change):
    activity = turn.activity.model_dump(by_alias=True, exclude_none=True)
    turn.activity = Activity.model_validate({**activity, **change})
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    turn.send_activity.assert_not_awaited()
    message = Activity(type="message", text="A completed answer")
    await progress.send_final(message)
    turn.send_activity.assert_awaited_once_with(message)
    assert not message.entities


async def test_rejected_status_updates_do_not_drop_the_answer_or_leak_errors(turn, caplog):
    turn.send_activity.side_effect = [
        RuntimeError("PRIVATE TRANSPORT DETAIL"),
        ResourceResponse(id="answer"),
    ]
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    await progress.update("Preparing the next step...")
    message = Activity(type="message", text="A completed answer")
    response = await progress.send_final(message)
    assert response.id == "answer"
    assert turn.send_activity.await_count == 2
    assert turn.send_activity.call_args.args[0] is message
    assert not message.entities
    assert "PRIVATE TRANSPORT DETAIL" not in caplog.text


async def test_rejected_stream_final_falls_back_to_the_unchanged_card(turn):
    turn.send_activity.side_effect = [
        ResourceResponse(id="stream-1"),
        RuntimeError("BadRequest"),
        ResourceResponse(id="answer"),
    ]
    progress = TeamsProgress(turn)
    await progress.update("Checking your incidents...")
    turn.clock.now = 2
    card = cards.incidents([], 0)
    assert await deliver(turn, card, progress=progress) == "answer"
    streamed, fallback = [call.args[0] for call in turn.send_activity.call_args_list[-2:]]
    assert any(entity.type == "streaminfo" for entity in streamed.entities)
    assert not any(entity.type == "streaminfo" for entity in fallback.entities)
    assert fallback.attachments[0].content == card
    assert fallback.text is None
    assert fallback.reply_to_id is None


@pytest.mark.parametrize("result", ["card", "knowledge", "error"])
async def test_model_progress_is_forwarded_and_finalized_on_all_reply_paths(
    monkeypatch, snow, memory, principal, turn, result
):
    context = ToolContext(principal, snow, memory, Actions(snow, memory), Mock(), "call")
    host, runtime = compose(monkeypatch, context)

    async def ask(tool_context, _prompt):
        yield "progress", "Checking your incidents..."
        turn.clock.now = 2
        yield "progress", "Preparing the next step..."
        turn.clock.now = 4
        if result == "error":
            raise DeskError("Please try again.")
        if result == "knowledge":
            tool_context.knowledge_searched = True
        else:
            tool_context.outbox.append(cards.incidents([], 0))
        yield "final", "A completed answer"

    runtime.agent.ask = ask
    await host.agent_app.handlers["message"](turn, None)
    messages = [call.args[0] for call in turn.send_activity.call_args_list]
    assert [message.type for message in messages] == ["typing", "typing", "message"]
    final = messages[-1]
    assert final.entities[0].model_dump(by_alias=True, exclude_none=True) == {
        "type": "streaminfo",
        "streamType": "final",
        "streamId": "stream-1",
    }
    if result == "knowledge":
        assert not final.attachments
        assert final.text.startswith("A completed answer")
    else:
        assert final.text is None
        assert final.attachments[0].content["body"][1]["text"] == (
            "Unable to continue" if result == "error" else "Your incidents"
        )
