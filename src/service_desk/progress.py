"""Native Teams informative updates without the SDK's text-streaming envelope."""

from __future__ import annotations

import asyncio
import logging
from time import monotonic
from typing import Any, cast

from microsoft_agents.activity import Activity, Entity, ResourceResponse

logger = logging.getLogger("service_desk")


class TeamsProgress:
    def __init__(self, context: Any) -> None:
        self.context = context
        activity = context.activity
        self.reply_to_id = getattr(activity, "id", None)
        self.enabled = bool(
            getattr(activity, "channel_id", None) == "msteams"
            and getattr(activity, "type", None) == "message"
            and getattr(getattr(activity, "conversation", None), "conversation_type", None)
            == "personal"
            and not getattr(activity, "value", None)
            and isinstance(self.reply_to_id, str)
            and self.reply_to_id
        )
        self.stream_id = ""
        self.sequence = 0
        self.last_sent = 0.0
        self.last_text = ""

    async def update(self, text: str) -> None:
        if not self.enabled or not text.strip() or text == self.last_text:
            return
        if self.stream_id and monotonic() - self.last_sent < 1:
            return
        self.sequence += 1
        data: dict[str, Any] = {
            "type": "streaminfo",
            "streamType": "informative",
            "streamSequence": self.sequence,
        }
        if self.stream_id:
            data["streamId"] = self.stream_id
        try:
            async with asyncio.timeout(3):
                response = await self.context.send_activity(
                    Activity(
                        type="typing",
                        text=text[:1000],
                        reply_to_id=self.reply_to_id,
                        entities=[Entity(**data)],
                    )
                )
            if not self.stream_id:
                if not isinstance(response.id, str) or not response.id:
                    self.enabled = False
                    return
                self.stream_id = response.id
            self.last_sent = monotonic()
            self.last_text = text
        except Exception as exc:
            self.enabled = False
            logger.warning("Teams progress update unavailable (%s).", type(exc).__name__)

    async def send_final(self, activity: Activity) -> ResourceResponse:
        stream_id, self.stream_id = self.stream_id, ""
        self.enabled = False
        if stream_id:
            delay = 1 - (monotonic() - self.last_sent)
            if delay > 0:
                await asyncio.sleep(delay)
            # Generic Entity avoids SDK defaults such as an empty streamResult on the wire.
            entity = Entity(type="streaminfo", streamType="final", streamId=stream_id)
            final = activity.model_copy(
                update={
                    "reply_to_id": self.reply_to_id,
                    "entities": [entity, *(activity.entities or [])],
                }
            )
            try:
                return cast(ResourceResponse, await self.context.send_activity(final))
            except Exception as exc:
                logger.warning(
                    "Teams progress finalization unavailable (%s); sending completed response.",
                    type(exc).__name__,
                )
        return cast(ResourceResponse, await self.context.send_activity(activity))
