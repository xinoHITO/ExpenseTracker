"""The job message shared by the webhook (producer) and the worker (consumer).

Kept stdlib-only so the Lambda can import it without extra dependencies.
The message carries only Telegram identifiers: the worker downloads the image
from Telegram itself, so no image ever touches AWS.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ReceiptJob:
    update_id: int
    chat_id: int
    message_id: int
    user_id: int
    file_id: str
    file_unique_id: str
    caption: str | None = None
    sent_at: int | None = None  # Unix time of the Telegram message
    version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, body: str) -> "ReceiptJob":
        data = json.loads(body)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class EditEvent:
    """A button tap or a typed reply from the user, used to correct a stored expense."""

    update_id: int
    chat_id: int
    user_id: int
    kind: str  # "button" or "reply"
    message_id: int  # the message the button is on, or the user's reply
    data: str | None = None  # callback data of the tapped button
    text: str | None = None  # text of the reply
    reply_to_message_id: int | None = None
    version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps({"type": "edit", **asdict(self)}, separators=(",", ":"))

    @classmethod
    def from_json(cls, body: str) -> "EditEvent":
        data = json.loads(body)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class CommandEvent:
    """A slash command typed by the user, e.g. "/mes septiembre" (command="mes", args="septiembre")."""

    update_id: int
    chat_id: int
    user_id: int
    message_id: int
    command: str  # lower case, without the slash or the @botname suffix
    args: str = ""
    version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps({"type": "command", **asdict(self)}, separators=(",", ":"))

    @classmethod
    def from_json(cls, body: str) -> "CommandEvent":
        data = json.loads(body)
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


def parse_job(body: str) -> "ReceiptJob | EditEvent | CommandEvent":
    kind = json.loads(body).get("type")
    if kind == "edit":
        return EditEvent.from_json(body)
    if kind == "command":
        return CommandEvent.from_json(body)
    return ReceiptJob.from_json(body)
