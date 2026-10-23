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
