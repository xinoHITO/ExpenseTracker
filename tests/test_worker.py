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
from expense_tracker.worker.dates import parse_receipt_date
from expense_tracker.worker.db import ExpenseStore, FailedJob, init_db, make_engine
from expense_tracker.worker.extractor import ExtractionError, OllamaExtractor
from expense_tracker.worker.preprocess import prepare_image
from expense_tracker.worker.processor import ReceiptProcessor
from expense_tracker.worker.schema import ReceiptExtraction, sanity_issues
from expense_tracker.worker.telegram import TelegramClient, TelegramFileGone

TODAY = dt.date(2026, 10, 23)

GOOD = {
    "merchant": "Tambo",
    "date_text": "20/10/2026",
    "total": 23.6,
    "currency": None,
    "tax": 3.6,
    "category": "groceries",
    "payment_method": "card",
    "line_items": [{"description": "Agua", "amount": 3.6}, {"description": "Pan", "amount": 20.0}],
    "raw_text": "TAMBO ...",
    "confidence": 0.9,
}


def ollama(responses: list[str], mode: str = "single", text_model: str = "", requests: list | None = None, num_ctx: int | None = None, items: bool | None = True) -> OllamaExtractor:
    """Fake Ollama. In single mode every call needs an image and a JSON schema; in
    two_step mode the first response is the transcription (image, no schema)."""
    calls = iter(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if requests is not None:
            requests.append(body)
        has_image = bool(body["messages"][0].get("images"))
        if mode == "single" or not has_image:
            assert body["format"]["type"] == "object"
        else:
            assert "format" not in body
        return httpx.Response(
            200,
            json={"message": {"content": next(calls)}, "prompt_eval_count": 2100, "eval_count": 50, "done_reason": "stop"},
        )

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(handle))
    extra = {} if items is None else {"extract_line_items": items}  # None = the class default
    return OllamaExtractor("http://ollama", "test-model", client=client, mode=mode, text_model=text_model, num_ctx=num_ctx, **extra)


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


def test_two_step_transcribes_then_structures_and_parses_date_in_code():
    seen: list = []
    text = "TAMBO\nFECHA: 20/10/2026 14:33\nTOTAL S/ 23.60"
    ex = ollama([text, json.dumps(GOOD)], mode="two_step", requests=seen)
    result = ex.extract(b"img", today=TODAY)

    assert result.receipt.purchase_date == dt.date(2026, 10, 20)
    assert result.receipt.raw_text == text
    assert len(seen) == 2
    assert seen[0]["messages"][0]["images"] and not seen[1]["messages"][0].get("images")
    assert text in seen[1]["messages"][0]["content"]  # step 2 sees the transcription
    assert result.model == "test-model"  # same model for both steps


def test_token_usage_is_recorded_per_step():
    ex = ollama(["TAMBO 20/10/2026", json.dumps(GOOD)], mode="two_step")
    result = ex.extract(b"img", today=TODAY)
    assert [(u.step, u.prompt_tokens, u.output_tokens, u.done_reason) for u in result.usage] == [
        ("transcribe", 2100, 50, "stop"),
        ("structure", 2100, 50, "stop"),
    ]
    assert "prompt 2100 tokens" in str(result.usage[0])


def test_usage_is_logged_only_in_debug_mode(caplog):
    caplog.set_level("INFO", logger="expense_tracker.worker.extractor")
    ollama([json.dumps(GOOD)]).extract(b"img", today=TODAY)
    assert "tokens:" not in caplog.text

    debug = ollama([json.dumps(GOOD)])
    debug.debug = True
    debug.extract(b"img", today=TODAY)
    assert "tokens: single (test-model): prompt 2100 tokens" in caplog.text


def test_empty_transcription_error_explains_the_context_problem():
    with pytest.raises(ExtractionError, match="OLLAMA_NUM_CTX"):
        ollama(["   "], mode="two_step").extract(b"img", today=TODAY)


def test_prepare_image_defaults_to_1024(jpeg_bytes):
    with Image.open(io.BytesIO(prepare_image(jpeg_bytes))) as img:
        assert max(img.size) == 1024


def test_line_items_are_not_requested_by_default():
    seen: list = []
    result = ollama([json.dumps(GOOD)], requests=seen, items=None).extract(b"img", today=TODAY)
    assert "line_items" not in seen[0]["format"]["properties"]
    assert "line_items" not in seen[0]["messages"][0]["content"]
    assert result.receipt.line_items == []
    assert result.receipt.total == 23.6 and result.issues == []  # no "items don't add up" check without items


def test_line_items_can_be_turned_on():
    seen: list = []
    result = ollama([json.dumps(GOOD)], requests=seen, items=True).extract(b"img", today=TODAY)
    assert "line_items" in seen[0]["format"]["properties"]
    assert '"line_items" lists each purchased item' in seen[0]["messages"][0]["content"]
    assert [i.description for i in result.receipt.line_items] == ["Agua", "Pan"]


def test_num_ctx_is_sent_to_ollama_for_every_call():
    seen: list = []
    ex = ollama(["TAMBO 20/10/2026", json.dumps(GOOD)], mode="two_step", requests=seen, num_ctx=4096)
    ex.extract(b"img", today=TODAY)
    assert [r["options"]["num_ctx"] for r in seen] == [4096, 4096]


def test_num_ctx_is_omitted_when_not_set():
    seen: list = []
    ollama([json.dumps(GOOD)], requests=seen).extract(b"img", today=TODAY)
    assert "num_ctx" not in seen[0]["options"]


def test_two_step_can_use_a_separate_text_model():
    seen: list = []
    ex = ollama(["TAMBO 20/10/2026", json.dumps(GOOD)], mode="two_step", text_model="qwen2.5:3b", requests=seen)
    result = ex.extract(b"img", today=TODAY)
    assert [r["model"] for r in seen] == ["test-model", "qwen2.5:3b"]
    assert result.model == "test-model+qwen2.5:3b"


def test_date_missing_from_model_is_recovered_from_transcription():
    no_date = dict(GOOD, date_text=None)
    result = ollama(["TAMBO\nFecha 20 oct 2026", json.dumps(no_date)], mode="two_step").extract(b"img", today=TODAY)
    assert result.receipt.purchase_date == dt.date(2026, 10, 20)


def test_unreadable_date_is_flagged_with_what_was_read():
    bad = dict(GOOD, date_text="ayer por la tarde")
    result = ollama([json.dumps(bad)]).extract(b"img", today=TODAY)
    assert result.receipt.purchase_date is None
    assert result.issues[0] == 'could not read the date "ayer por la tarde"'
    assert "no date found" not in result.issues


def test_empty_transcription_is_an_error():
    with pytest.raises(ExtractionError):
        ollama(["   "], mode="two_step").extract(b"img", today=TODAY)


def test_sanity_flags_mismatch_future_date_and_low_confidence():
    bad = dict(GOOD, total=100.0, date_text="01/01/2027", confidence=0.2)
    result = ollama([json.dumps(bad)]).extract(b"img", today=TODAY)
    assert any("sum to" in i for i in result.issues)
    assert "date is in the future" in result.issues
    assert any("low model confidence" in i for i in result.issues)


@pytest.mark.parametrize("text,expected", [
    ("20/10/2026", dt.date(2026, 10, 20)),
    ("20-10-26", dt.date(2026, 10, 20)),
    ("2026-10-20", dt.date(2026, 10, 20)),
    ("05/10/2026", dt.date(2026, 10, 5)),   # ambiguous: day-first wins
    ("10/20/2026", dt.date(2026, 10, 20)),  # day-first impossible: month-first
    ("20.10.2026 14:33", dt.date(2026, 10, 20)),
    ("20 oct 2026", dt.date(2026, 10, 20)),
    ("20 de Octubre de 2026", dt.date(2026, 10, 20)),
    ("Oct 20, 2026", dt.date(2026, 10, 20)),
    ("Fecha: 03/11/25 12:00", dt.date(2025, 11, 3)),
    ("31/12/99", dt.date(1999, 12, 31)),
    ("sin fecha", None),
    ("", None),
    (None, None),
])
def test_parse_receipt_date(text, expected):
    assert parse_receipt_date(text, TODAY) == expected


def test_day_first_in_the_future_falls_back_to_month_first():
    assert parse_receipt_date("11/10/2026", dt.date(2026, 10, 12)) == dt.date(2026, 10, 11)
    assert parse_receipt_date("12/10/2026", dt.date(2026, 10, 11)) == dt.date(2026, 10, 12)  # both ok: day-first (tomorrow)


def test_items_excluding_tax_still_match():
    r = ReceiptExtraction.model_validate(dict(GOOD, purchase_date="2026-10-20", total=23.6, tax=3.6, line_items=[{"description": "x", "amount": 20}]))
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
    proc = ReceiptProcessor(tg, ollama([json.dumps(dict(GOOD, date_text=dt.date.today().strftime("%d/%m/%Y")))]), store)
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
