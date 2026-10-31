"""Entry point for the home worker: `expense-worker`."""

from __future__ import annotations

import logging
import signal

import boto3

from .config import get_settings
from .commands import CommandHandler
from .consumer import QueueConsumer
from .editor import ExpenseEditor
from .db import ExpenseStore, init_db, make_engine
from .extractor import OllamaExtractor
from .processor import ReceiptProcessor
from .telegram import TelegramClient


def build_consumer() -> QueueConsumer:
    s = get_settings()
    missing = [name for name in ("telegram_bot_token", "queue_url") if not getattr(s, name)]
    if missing:
        raise SystemExit(f"missing settings: {', '.join(n.upper() for n in missing)} (see .env.example)")
    engine = make_engine(s.database_url)
    init_db(engine)
    telegram = TelegramClient(s.telegram_bot_token)
    store = ExpenseStore(engine)
    processor = ReceiptProcessor(
        telegram=telegram,
        extractor=OllamaExtractor(
            base_url=s.ollama_url,
            model=s.ollama_model,
            keep_alive=s.ollama_keep_alive,
            timeout=s.ollama_timeout_seconds,
            default_currency=s.default_currency,
            review_threshold=s.review_confidence_threshold,
            text_model=s.ollama_text_model,
            mode=s.extraction_mode,
            num_ctx=s.ollama_num_ctx,
            debug=s.debug_mode,
        ),
        store=store,
        max_image_side=s.max_image_side,
    )
    return QueueConsumer(
        sqs=boto3.client(
            "sqs",
            region_name=s.aws_region,
            aws_access_key_id=s.aws_access_key_id,
            aws_secret_access_key=s.aws_secret_access_key,
        ),
        queue_url=s.queue_url,
        processor=processor,
        editor=ExpenseEditor(telegram, store, s.timezone, s.default_currency),
        commands=CommandHandler(telegram, store, s.timezone, s.default_currency),
        wait_seconds=s.sqs_wait_seconds,
        max_receive_count=s.max_receive_count,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    consumer = build_consumer()

    def _stop(signum, _frame):
        logging.info("signal %s received, finishing current job then exiting", signum)
        consumer.stop()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    consumer.run()


if __name__ == "__main__":
    main()
