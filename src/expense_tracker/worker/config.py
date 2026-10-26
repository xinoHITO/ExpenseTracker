"""Worker settings, read from environment variables or a .env file."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram
    # Required by the worker; the `expense-db` commands work without them.
    telegram_bot_token: str = Field("", description="Token from BotFather")

    # AWS SQS. Credentials come from the usual boto3 sources (AWS_PROFILE,
    # AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, ~/.aws/credentials).
    queue_url: str = ""
    aws_region: str = "us-east-1"
    # Optional: read from .env so `expense-worker` works without exporting them.
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    # 20 s is the SQS maximum and keeps polling at ~130K requests/month,
    # far inside the 1M always-free allowance. Do not lower it.
    sqs_wait_seconds: int = Field(20, ge=1, le=20)
    # Must match maxReceiveCount of the redrive policy in infra/template.yaml.
    max_receive_count: int = 3

    # Database: SQLite to start, Postgres later, e.g.
    # postgresql+psycopg://expenses:secret@homeserver/expenses
    database_url: str = "sqlite:///expenses.db"

    # Local model served by Ollama
    ollama_url: str = "http://localhost:11434"
    # Vision model: reads the receipt image.
    ollama_model: str = "qwen2.5vl:3b"
    # Text model for step 2 (text -> JSON). Empty reuses the vision model, which
    # needs no extra memory. A separate small text model, e.g. "qwen2.5:3b",
    # often follows the JSON format better; Ollama keeps only one loaded at a time.
    ollama_text_model: str = ""
    # "two_step": image -> text, then text -> JSON.  "single": image -> JSON in one go.
    extraction_mode: str = "two_step"
    # Ollama keeps the model in memory this long after the last request, then
    # unloads it to free the GPU.
    ollama_keep_alive: str = "10m"
    # Context window passed to Ollama per request. Ollama's own default can be 32768,
    # which reserves several GB of memory the model never uses for a receipt (about
    # 2-4K tokens). Raise it only if long receipts get cut off.
    ollama_num_ctx: int = Field(4096, ge=1024)
    ollama_timeout_seconds: float = 240.0

    # Receipts
    default_currency: str = "PEN"
    # Longest side, in pixels, the photo is shrunk to before the model sees it. Fewer pixels
    # means fewer image tokens and a faster, lighter run. Raise it (e.g. 1280, 1600) if
    # small print gets misread.
    max_image_side: int = Field(1024, ge=256)
    # Ask the model for each purchased item too. Off by default: the total is what
    # matters, and skipping items makes the answer shorter and the run faster.
    extract_line_items: bool = False

    # Print/log how many tokens each model call used (and why it stopped).
    debug_mode: bool = False

    # Results below this confidence are saved but flagged for review.
    review_confidence_threshold: float = 0.6


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
