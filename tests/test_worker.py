import datetime as dt
import io
import json
from decimal import Decimal

import boto3
import httpx
import pytest
from moto import mock_aws
from PIL import Image

from expense_tracker.worker.consumer import QueueConsumer
from expense_tracker.worker.db import ExpenseStore, FailedJob, init_db, make_engine
from expense_tracker.worker.extractor import ExtractionError, OllamaExtractor
from expense_tracker.worker.preprocess import prepare_image
from expense_tracker.worker.processor import ReceiptProcessor
from expense_tracker.worker.schema import ReceiptExtraction, sanity_issues
from expense_tracker.worker.telegram import TelegramClient, TelegramFileGone

TODAY = dt.date(2026, 10, 23)

GOOD = {
    "merchant": "Tambo",
    "purchase_date": "2026-10-20",
    "total": 23.6,
    "currency": None,
    "tax": 3.6,
    "category": "groceries",
    "payment_method": "card",
    "line_items": [{"description": "Agua", "amount": 3.6}, {"description": "Pan", "amount": 20.0}],
    "raw_text": "TAMBO ...",
    "confidence": 0.9,
}


def ollama(responses: list[str]) -> OllamaExtractor:
    calls = iter(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["messages"][0]["images"]
        assert body["format"]["type"] == "object"
        return httpx.Response(200, json={"message": {"content": next(calls)}})

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handle))
    return OllamaExtractor("http://ollama", "test-model", client=client)


class FakeTelegram:
    def __init__(self, image: bytes, gone: bool = False):
        self.image, self.gone, self.sent = image, gone, []

    def download_file(self, file_id):
        if self.gone:
            raise TelegramFileGone("file is too old")
        return self.image

    def send_message(self, chat_id, text, reply_to=None):
        self.sent.append((chat_id, text))


@pytest.fixture
def store():
    engine = make_engine("sqlite://")
    init_db(engine)
    return ExpenseStore(engine)


# --- schema / extractor ---------------------------------------------------

def test_extract_fills_default_currency_and_passes_checks():
    result = ollama([json.dumps(GOOD)]).extract(b"img", today=TODAY)
    assert result.receipt.currency == "PEN"
    assert result.issues == []


def test_extract_retries_once_on_bad_json():
    result = ollama(["not json", json.dumps(GOOD)]).extract(b"img", today=TODAY)
    assert result.receipt.merchant == "Tambo"


def test_extract_gives_up_after_two_bad_outputs():
    with pytest.raises(ExtractionError):
        ollama(["{", "{"]).extract(b"img", today=TODAY)


def test_sanity_flags_mismatch_future_date_and_low_confidence():
    bad = dict(GOOD, total=100.0, purchase_date="2027-01-01", confidence=0.2)
    result = ollama([json.dumps(bad)]).extract(b"img", today=TODAY)
    assert any("sum to" in i for i in result.issues)
    assert "date is in the future" in result.issues
    assert any("low model confidence" in i for i in result.issues)


def test_items_excluding_tax_still_match():
    r = ReceiptExtraction.model_validate(dict(GOOD, total=23.6, tax=3.6, line_items=[{"description": "x", "amount": 20}]))
    assert sanity_issues(r, today=TODAY) == []


def test_prepare_image_resizes_and_outputs_jpeg(jpeg_bytes):
    out = prepare_image(jpeg_bytes, max_side=1600)
    with Image.open(io.BytesIO(out)) as img:
        assert img.format == "JPEG" and max(img.size) == 1600


# --- telegram client -----------------------------------------------------

def test_telegram_download_and_expired_file():
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getFile"):
            if json.loads(request.content)["file_id"] == "old":
                return httpx.Response(400, json={"ok": False, "description": "Bad Request: file is too big"})
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/a.jpg"}})
        assert request.url.path == "/file/botTOKEN/photos/a.jpg"
        return httpx.Response(200, content=b"JPEG")

    tg = TelegramClient("TOKEN", httpx.Client(transport=httpx.MockTransport(handle)))
    assert tg.download_file("new") == b"JPEG"
    with pytest.raises(TelegramFileGone):
        tg.download_file("old")


# --- processor + db ------------------------------------------------------

def test_process_stores_expense_and_replies(job, jpeg_bytes, store):
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama([json.dumps(dict(GOOD, purchase_date=str(dt.date.today())))]), store)
    expense = proc.process(job)

    assert expense.total == Decimal("23.60") and expense.currency == "PEN"
    assert [i.description for i in expense.items] == ["Agua", "Pan"]
    assert not expense.needs_review
    [(chat, text)] = tg.sent
    assert chat == 42 and "Tambo" in text and "PEN 23.60" in text


def test_redelivered_job_is_not_processed_twice(job, jpeg_bytes, store):
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama([json.dumps(GOOD)]), store)  # only one model answer available
    first = proc.process(job)
    again = proc.process(job)
    assert again.id == first.id and len(tg.sent) == 1


def test_same_image_in_new_message_is_flagged(job, jpeg_bytes, store):
    from dataclasses import replace

    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama([json.dumps(GOOD)] * 2), store)
    first = proc.process(job)
    second = proc.process(replace(job, update_id=job.update_id + 1))
    assert second.duplicate_of_id == first.id and second.needs_review


def test_month_summary(job, jpeg_bytes, store):
    proc = ReceiptProcessor(FakeTelegram(jpeg_bytes), ollama([json.dumps(GOOD)]), store)
    proc.process(job)
    assert store.month_summary(2026, 10) == [("groceries", "PEN", Decimal("23.60"), 1)]
    assert store.month_summary(2026, 11) == []


# --- consumer ------------------------------------------------------------

@pytest.fixture
def sqs_queue():
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="receipts", Attributes={"VisibilityTimeout": "0"})["QueueUrl"]
        yield sqs, url


def count(sqs, url) -> int:
    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"])
    return sum(int(v) for v in attrs["Attributes"].values())


def test_consumer_deletes_after_success(sqs_queue, job, jpeg_bytes, store):
    sqs, url = sqs_queue
    sqs.send_message(QueueUrl=url, MessageBody=job.to_json())
    proc = ReceiptProcessor(FakeTelegram(jpeg_bytes), ollama([json.dumps(GOOD)]), store)
    QueueConsumer(sqs, url, proc, wait_seconds=1).poll_once()
    assert count(sqs, url) == 0
    assert store.find_by_update(job.update_id) is not None


def test_consumer_keeps_message_on_transient_error(sqs_queue, job, jpeg_bytes, store):
    sqs, url = sqs_queue
    sqs.send_message(QueueUrl=url, MessageBody=job.to_json())
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama(["{", "{"]), store)
    QueueConsumer(sqs, url, proc, wait_seconds=1, max_receive_count=3).poll_once()
    assert count(sqs, url) == 1 and tg.sent == []


def test_consumer_notifies_on_last_attempt(sqs_queue, job, jpeg_bytes, store):
    sqs, url = sqs_queue
    sqs.send_message(QueueUrl=url, MessageBody=job.to_json())
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama(["{", "{"]), store)
    QueueConsumer(sqs, url, proc, wait_seconds=1, max_receive_count=1).poll_once()
    assert len(tg.sent) == 1 and "dead-letter" in tg.sent[0][1]


def test_consumer_drops_permanent_failure_and_records_it(sqs_queue, job, jpeg_bytes, store):
    sqs, url = sqs_queue
    sqs.send_message(QueueUrl=url, MessageBody=job.to_json())
    tg = FakeTelegram(jpeg_bytes, gone=True)
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, wait_seconds=1).poll_once()
    assert count(sqs, url) == 0
    assert "couldn't process" in tg.sent[0][1]
    with store._sessions() as s:
        assert s.query(FailedJob).count() == 1
