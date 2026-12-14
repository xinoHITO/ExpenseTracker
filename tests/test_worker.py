import datetime as dt
import io
import json
from decimal import Decimal
from types import SimpleNamespace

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
from expense_tracker.worker.telegram import TelegramClient, TelegramFileGone

TODAY = dt.date(2026, 10, 23)

GOOD = {
    "merchant": "Tambo",
    "date_text": "20/10/2026",
    "total": 23.6,
    "currency": None,
    "tax": 3.6,
    "category": "🥬Viveres",
    "payment_method": "💳Tarjeta",
    "raw_text": "TAMBO ...",
    "confidence": 0.9,
}


def ollama(responses: list[str], mode: str = "single", text_model: str = "", requests: list | None = None, num_ctx: int | None = None) -> OllamaExtractor:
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
    return OllamaExtractor("http://ollama", "test-model", client=client, mode=mode, text_model=text_model, num_ctx=num_ctx)


class FakeTelegram:
    def __init__(self, image: bytes, gone: bool = False):
        self.image, self.gone, self.sent = image, gone, []

    def download_file(self, file_id):
        if self.gone:
            raise TelegramFileGone("file is too old")
        return self.image

    def send_message(self, chat_id, text, reply_to=None, reply_markup=None):
        self.sent.append((chat_id, text))
        self.markups = getattr(self, "markups", []) + [reply_markup]
        return 500 + len(self.sent)

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited = getattr(self, "edited", []) + [(message_id, text)]

    def edit_markup(self, chat_id, message_id, reply_markup):
        self.markup_edits = getattr(self, "markup_edits", []) + [(message_id, reply_markup)]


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


def test_only_receipt_level_fields_are_requested():
    seen: list = []
    ollama([json.dumps(GOOD)], requests=seen).extract(b"img", today=TODAY)
    assert "line_items" not in seen[0]["format"]["properties"]
    assert "items" not in seen[0]["messages"][0]["content"].lower()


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
    assert result.issues[0] == 'no se pudo leer la fecha "ayer por la tarde"'
    assert "no date found" not in result.issues


def test_empty_transcription_is_an_error():
    with pytest.raises(ExtractionError):
        ollama(["   "], mode="two_step").extract(b"img", today=TODAY)


def test_sanity_flags_future_date_missing_total_and_low_confidence():
    bad = dict(GOOD, total=None, date_text="01/01/2027", confidence=0.2)
    result = ollama([json.dumps(bad)]).extract(b"img", today=TODAY)
    assert "no se encontró el total" in result.issues
    assert "la fecha está en el futuro" in result.issues
    assert any("baja confianza" in i for i in result.issues)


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


def test_telegram_retries_failed_connections_then_sends(caplog):
    attempts = []

    def handle(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) < 3:
            raise httpx.ConnectTimeout("_ssl.c:993: The handshake operation timed out")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    tg = TelegramClient("TOKEN", httpx.Client(transport=httpx.MockTransport(handle)), retry_delays=(0, 0, 0))
    assert tg.send_message(42, "hola") == 77
    assert len(attempts) == 3 and "retrying" in caplog.text


def test_telegram_gives_up_after_the_last_retry():
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network is unreachable")

    tg = TelegramClient("TOKEN", httpx.Client(transport=httpx.MockTransport(handle)), retry_delays=(0, 0))
    with pytest.raises(httpx.ConnectError):
        tg.send_message(42, "hola")


def test_telegram_does_not_retry_once_the_request_was_sent():
    attempts = []

    def handle(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("no answer")

    tg = TelegramClient("TOKEN", httpx.Client(transport=httpx.MockTransport(handle)), retry_delays=(0, 0))
    with pytest.raises(httpx.ReadTimeout):
        tg.send_message(42, "hola")
    assert len(attempts) == 1  # Telegram may have sent it already: no duplicate message


# --- processor + db ------------------------------------------------------

def test_process_stores_expense_and_replies(job, jpeg_bytes, store):
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama([json.dumps(dict(GOOD, date_text=dt.date.today().strftime("%d/%m/%Y")))]), store)
    expense = proc.process(job)

    assert expense.total == Decimal("23.60") and expense.currency == "PEN"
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
    assert store.month_summary(2026, 10) == [("🥬Viveres", "PEN", Decimal("23.60"), 1)]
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
    assert len(tg.sent) == 1 and "cola de errores" in tg.sent[0][1]


def test_consumer_drops_permanent_failure_and_records_it(sqs_queue, job, jpeg_bytes, store):
    sqs, url = sqs_queue
    sqs.send_message(QueueUrl=url, MessageBody=job.to_json())
    tg = FakeTelegram(jpeg_bytes, gone=True)
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, wait_seconds=1).poll_once()
    assert count(sqs, url) == 0
    assert "No pude procesar" in tg.sent[0][1]
    with store._sessions() as s:
        assert s.query(FailedJob).count() == 1


# --- editing from Telegram -------------------------------------------------

from expense_tracker.messages import EditEvent, parse_job  # noqa: E402
from expense_tracker.worker.editor import ExpenseEditor, InvalidValue, parse_total  # noqa: E402


def ev(kind="button", **kw) -> EditEvent:
    base = dict(update_id=2000, chat_id=42, user_id=42, kind=kind, message_id=300)
    return EditEvent(**{**base, **kw})


@pytest.fixture
def saved(job, jpeg_bytes, store):
    tg = FakeTelegram(jpeg_bytes)
    proc = ReceiptProcessor(tg, ollama([json.dumps(dict(GOOD, merchant=None))]), store)
    expense = proc.process(job)
    return tg, store, expense, ExpenseEditor(tg, store)


def test_summary_has_an_edit_button(saved):
    tg, _, expense, _ = saved
    assert tg.markups[0]["inline_keyboard"][0][0]["callback_data"] == f"e:{expense.id}"


def test_edit_events_round_trip_through_the_queue_format():
    e = ev(data="e:1")
    assert parse_job(e.to_json()) == e


@pytest.mark.parametrize(
    "text,expected",
    [("23.60", "23.60"), ("23,60", "23.60"), ("S/ 1,234.50", "1234.50"), ("1.234,50", "1234.50"), ("S/. 5", "5.00")],
)
def test_parse_total(text, expected):
    assert parse_total(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["abc", "0", ""])
def test_parse_total_rejects_nonsense(text):
    with pytest.raises(InvalidValue):
        parse_total(text)


def test_edit_button_opens_field_menu_and_close_restores(saved):
    tg, _, expense, editor = saved
    editor.handle(ev(data=f"e:{expense.id}"))
    editor.handle(ev(data=f"x:{expense.id}"))
    menu, closed = [m for _, m in tg.markup_edits]
    assert len(menu["inline_keyboard"]) == 3
    assert closed["inline_keyboard"][0][0]["callback_data"] == f"e:{expense.id}"


def test_pick_category_from_buttons_updates_the_message(saved):
    tg, store, expense, editor = saved
    editor.handle(ev(data=f"f:{expense.id}:category"))
    assert any(b["callback_data"] == f"v:{expense.id}:category:🚌Transporte" for r in tg.markup_edits[0][1]["inline_keyboard"] for b in r)
    editor.handle(ev(data=f"v:{expense.id}:category:🚌Transporte"))
    assert store.get(expense.id).category == "🚌Transporte"
    assert "🚌Transporte" in tg.edited[0][1] and tg.edited[0][0] == 300


def test_typed_reply_changes_total_and_clears_review_flag(saved):
    tg, store, expense, editor = saved
    assert store.get(expense.id).needs_review  # merchant was missing
    editor.handle(ev(data=f"f:{expense.id}:total", message_id=300))
    assert tg.markups[-1]["force_reply"] is True  # the answer shows as a reply to the prompt
    prompt_id = 500 + len(tg.sent)

    editor.handle(ev("reply", message_id=310, text="S/ 99,90", reply_to_message_id=prompt_id))
    updated = store.get(expense.id)
    assert updated.total == Decimal("99.90") and not updated.needs_review
    assert "PEN 99.90" in tg.edited[-1][1] and tg.edited[-1][0] == 300
    assert store.get_pending(42) is None


def test_bad_value_keeps_the_prompt_open(saved):
    tg, store, expense, editor = saved
    editor.handle(ev(data=f"f:{expense.id}:date"))
    editor.handle(ev("reply", message_id=311, text="soon"))
    assert "no pude leer" in tg.sent[-1][1]
    assert store.get_pending(42) is not None
    editor.handle(ev("reply", message_id=312, text="05/10/2026"))
    assert store.get(expense.id).purchase_date == dt.date(2026, 10, 5)


def test_other_chats_cannot_edit_an_expense(saved):
    tg, store, expense, editor = saved
    editor.handle(ev(chat_id=99, data=f"v:{expense.id}:category:🚌Transporte"))
    assert store.get(expense.id).category == "🥬Viveres"


def test_consumer_routes_edit_events_and_deletes_them(sqs_queue, saved):
    sqs, url = sqs_queue
    tg, store, expense, editor = saved
    sqs.send_message(QueueUrl=url, MessageBody=ev(data=f"v:{expense.id}:payment:💵Efectivo").to_json())
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, editor=editor, wait_seconds=1).poll_once()
    assert count(sqs, url) == 0
    assert store.get(expense.id).payment_method == "💵Efectivo"


def test_every_button_path_puts_a_keyboard_back(saved):
    tg, _, expense, editor = saved
    editor.handle(ev(data=f"v:{expense.id}:category:nonsense"))  # invalid value
    editor.handle(ev(data=f"z:{expense.id}"))  # unknown action
    editor.handle(ev(data=f"f:{expense.id}:total"))  # prompt sent, menu restored
    kinds = [m["inline_keyboard"][0][0]["callback_data"] for _, m in tg.markup_edits]
    assert kinds == [f"e:{expense.id}", f"e:{expense.id}", f"f:{expense.id}:merchant"]


def test_text_without_an_open_prompt_asks_for_a_photo(saved):
    tg, _, _, editor = saved
    editor.handle(ev("reply", message_id=320, text="hola"))
    assert "foto" in tg.sent[-1][1]


def test_prompt_expires_after_ten_minutes(saved):
    import datetime as dt

    tg, store, expense, editor = saved
    editor.handle(ev(data=f"f:{expense.id}:total"))
    assert store.get_pending(42, max_age=dt.timedelta(minutes=10)) is not None
    assert store.get_pending(42, max_age=dt.timedelta(seconds=-1)) is None  # older than the limit: dropped
    editor.handle(ev("reply", message_id=322, text="55"))
    assert store.get(expense.id).total == Decimal("23.60") and "foto" in tg.sent[-1][1]


def test_a_new_prompt_replaces_the_old_one(saved):
    tg, store, expense, editor = saved
    editor.handle(ev(data=f"f:{expense.id}:total"))
    editor.handle(ev(data=f"f:{expense.id}:merchant"))
    assert store.get_pending(42).field == "merchant"
    editor.handle(ev("reply", message_id=323, text="Tambo Centro"))
    assert store.get(expense.id).merchant == "Tambo Centro"


def test_reply_to_an_older_prompt_is_refused(saved):
    tg, store, expense, editor = saved
    editor.handle(ev(data=f"f:{expense.id}:total"))
    old_prompt = 500 + len(tg.sent)
    editor.handle(ev(data=f"f:{expense.id}:merchant"))  # replaces the open prompt
    editor.handle(ev("reply", message_id=330, text="55", reply_to_message_id=old_prompt))
    assert "ya no está activa" in tg.sent[-1][1]
    assert store.get(expense.id).total == Decimal("23.60")


def test_unknown_expense_id_removes_the_keyboard(saved):
    tg, store, _, editor = saved
    editor.handle(ev(data="e:9999"))
    assert tg.markup_edits[-1] == (300, {"inline_keyboard": []})


# --- /mes and /cancelar ----------------------------------------------------

from expense_tracker.messages import CommandEvent  # noqa: E402
from expense_tracker.worker.commands import CommandHandler  # noqa: E402
from expense_tracker.worker.report import format_month_report, parse_month_arg  # noqa: E402

OCT = dt.date(2026, 10, 29)


@pytest.mark.parametrize(
    "args,expected",
    [
        ("", (2026, 10)),
        ("9", (2026, 9)),
        ("septiembre", (2026, 9)),
        ("Sep", (2026, 9)),
        ("september", (2026, 9)),
        ("octubre", (2026, 10)),
        ("diciembre", (2025, 12)),  # most recent December that is not in the future
        ("sep 2025", (2025, 9)),
        ("9 2025", (2025, 9)),
        ("diciembre 2026", (2026, 12)),  # an explicit year is respected
        ("13", None),
        ("0", None),
        ("ayer", None),
        ("hola", None),
        ("sep 2025 extra", None),
    ],
)
def test_parse_month_arg(args, expected):
    assert parse_month_arg(args, OCT) == expected


def test_report_groups_by_currency_and_shows_share():
    rows = [
        ("🥬Viveres", "PEN", Decimal("300.00"), 2),
        ("🍔Comida", "PEN", Decimal("100.00"), 1),
        ("Otros", "USD", Decimal("25.00"), 1),
    ]
    text = format_month_report(2026, 10, rows, to_review=2, undated=3)
    assert "<b>Octubre 2026</b>" in text
    assert "PEN 400.00</b> · 3 gastos" in text and "🥬Viveres      PEN 300.00 (75%) · 2" in text
    assert "USD 25.00</b> · 1 gasto" in text
    assert "⚠️ 2 por revisar" in text and "3 sin fecha" in text


def test_report_for_an_empty_month():
    assert "Sin gastos en septiembre 2026" in format_month_report(2026, 9, [])


def cmd(command, args="", **kw) -> CommandEvent:
    base = dict(update_id=3000, chat_id=42, user_id=42, message_id=400, command=command, args=args)
    return CommandEvent(**{**base, **kw})


@pytest.fixture
def commands(saved):
    tg, store, expense, _ = saved
    return tg, store, expense, CommandHandler(tg, store)


def test_mes_reports_the_month_of_the_stored_purchase_date(commands):
    tg, store, expense, handler = commands
    handler.handle(cmd("mes", "octubre 2026"))  # GOOD has date_text 20/10/2026
    text = tg.sent[-1][1]
    assert "Octubre 2026" in text and "PEN 23.60" in text and "🥬Viveres" in text
    handler.handle(cmd("mes", "septiembre 2026"))
    assert "Sin gastos en septiembre 2026" in tg.sent[-1][1]


def test_mes_with_a_bad_argument_explains(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("mes", "hola"))
    assert "No entendí el mes" in tg.sent[-1][1]


def test_unknown_command(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("foo"))
    assert "No conozco ese comando" in tg.sent[-1][1]


def test_cancelar_closes_the_open_prompt(saved):
    tg, store, expense, editor = saved
    handler = CommandHandler(tg, store)
    handler.handle(cmd("cancelar"))
    assert "No hay nada que cancelar" in tg.sent[-1][1]
    editor.handle(ev(data=f"f:{expense.id}:total"))
    handler.handle(cmd("cancelar"))
    assert store.get_pending(42) is None and "Cancelado" in tg.sent[-1][1]


def _last_expense(store):
    return store.find_by_update(3000)


def test_pago_with_amount_saves_a_cash_expense(commands):
    tg, store, _, handler = commands
    handler.handle(cmd("pago", "12,50 cafeteria sarcletti"))
    e = _last_expense(store)
    assert (e.total, e.currency, e.merchant, e.model) == (Decimal("12.50"), "PEN", "cafeteria sarcletti", "manual")
    assert e.payment_method == "💵Efectivo" and e.telegram_file_unique_id == "manual"
    assert "12.50" in tg.sent[-1][1]


@pytest.mark.parametrize("arg", ["abc", "0", "-5"])
def test_pago_rejects_bad_amounts(commands, arg):
    tg, store, _, handler = commands
    handler.handle(cmd("pago", arg))
    assert _last_expense(store) is None and "Disculpa" in tg.sent[-1][1]


def test_pago_without_amount_asks_then_the_reply_saves(saved):
    tg, store, _, editor = saved
    handler = CommandHandler(tg, store)
    handler.handle(cmd("pago"))
    pending = store.get_pending(42)
    assert pending.field == "pago" and pending.expense_id is None
    editor.handle(ev(kind="reply", text="25", reply_to_message_id=pending.prompt_message_id, update_id=3000))
    e = _last_expense(store)
    assert e.total == Decimal("25.00") and store.get_pending(42) is None


def test_pago_reply_accepts_a_merchant(saved):
    tg, store, _, editor = saved
    CommandHandler(tg, store).handle(cmd("pago"))
    pending = store.get_pending(42)
    editor.handle(ev(kind="reply", text="21 heladería 4d", reply_to_message_id=pending.prompt_message_id, update_id=3000))
    e = _last_expense(store)
    assert e.total == Decimal("21.00") and e.merchant == "heladería 4d"


def test_pago_redelivery_does_not_duplicate(commands):
    tg, store, _, handler = commands
    handler.handle(cmd("pago", "10"))
    handler.handle(cmd("pago", "10"))
    assert len([m for m in tg.sent if "10.00" in m[1]]) == 1


def test_command_event_round_trips_and_consumer_routes_it(sqs_queue, saved):
    sqs, url = sqs_queue
    tg, store, expense, editor = saved
    event = cmd("mes", "octubre 2026")
    assert parse_job(event.to_json()) == event
    sqs.send_message(QueueUrl=url, MessageBody=event.to_json())
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, editor=editor, commands=CommandHandler(tg, store), wait_seconds=1).poll_once()
    assert count(sqs, url) == 0 and "Octubre 2026" in tg.sent[-1][1]


# --- currency codes --------------------------------------------------------

from expense_tracker.worker.currency import to_iso_code  # noqa: E402


@pytest.mark.parametrize(
    "text,expected",
    [
        ("PEN", "PEN"), ("pen", "PEN"), ("S/", "PEN"), ("S/.", "PEN"), ("S/ ", "PEN"),
        ("USD", "USD"), ("US$", "USD"), ("$", "USD"), ("€", "EUR"), ("EUR", "EUR"),
        ("R$", "BRL"), ("£", "GBP"),
        ("", None), (None, None), ("xyz", None), ("soles", None),
    ],
)  # fmt: skip
def test_to_iso_code(text, expected):
    assert to_iso_code(text) == expected


def test_symbol_from_the_model_is_stored_as_an_iso_code():
    result = ollama([json.dumps(dict(GOOD, currency="S/."))]).extract(b"img", today=TODAY)
    assert result.receipt.currency == "PEN"
    assert not any("moneda" in i for i in result.issues)


def test_unknown_currency_falls_back_to_default_and_is_flagged():
    result = ollama([json.dumps(dict(GOOD, currency="soles"))]).extract(b"img", today=TODAY)
    assert result.receipt.currency == "PEN"
    assert any('moneda no reconocida "soles"' in i for i in result.issues)


# --- /gastos ---------------------------------------------------------------

from expense_tracker.worker.listing import BY_CATEGORY, BY_PAYMENT_METHOD, format_group_list, group_menu  # noqa: E402
from expense_tracker.worker.schema import Category, PaymentMethod  # noqa: E402


def _picker_buttons(markup):
    return [b for row in markup["inline_keyboard"] for b in row]


def test_gastos_shows_the_categories_of_the_month(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("gastos", "octubre 2026"))
    assert "octubre 2026" in tg.sent[-1][1] and "Elige una categoría" in tg.sent[-1][1]
    buttons = _picker_buttons(tg.markups[-1])
    assert [(b["text"], b["callback_data"]) for b in buttons] == [("🥬Viveres (1)", "g:2026-10:🥬Viveres")]


def test_gastos_for_a_month_without_expenses(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("gastos", "septiembre 2026"))
    assert "Sin gastos en septiembre 2026" in tg.sent[-1][1] and tg.markups[-1] is None


def test_gastos_with_a_bad_argument_explains(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("gastos", "hola"))
    assert "No entendí el mes" in tg.sent[-1][1]


def test_tapping_a_category_lists_its_expenses_and_restores_the_picker(commands):
    tg, store, _, handler = commands
    handler.handle(cmd("pago", "12,50 taxi"))  # 💵Efectivo, category Otros, dated today (not October)
    handler.by_category.handle(ev(data="g:2026-10:🥬Viveres", message_id=600))
    text = tg.sent[-1][1]
    assert "🥬Viveres" in text and "20/10" in text and "PEN 23.60" in text and "1 gasto" in text
    assert "taxi" not in text
    assert tg.markup_edits[-1] == (600, group_menu(BY_CATEGORY, 2026, 10, [("🥬Viveres", 1)]))


def test_category_list_sums_per_currency_and_flags_review():
    def e(day, total, currency="PEN", review=False):
        return SimpleNamespace(purchase_date=dt.date(2026, 10, day), merchant="Tambo", total=Decimal(total),
                               currency=currency, payment_method="💳Tarjeta", needs_review=review)
    [text] = format_group_list(BY_CATEGORY, 2026, 10, "🍔Comida", [e(1, "10.00"), e(2, "5.50", review=True), e(3, "3", "USD")])
    assert "PEN 15.50" in text and "USD 3.00" in text and "3 gastos" in text and "⚠️ 02/10" in text


def test_long_category_lists_are_split_under_the_telegram_limit():
    rows = [SimpleNamespace(purchase_date=dt.date(2026, 10, 1), merchant="x" * 80, total=Decimal(1), currency="PEN",
                            payment_method=None, needs_review=False)] * 200
    messages = format_group_list(BY_CATEGORY, 2026, 10, "Otros", rows)
    assert len(messages) > 1 and all(len(m) <= 4096 for m in messages) and "200 gastos" in messages[-1]


def test_category_buttons_fit_in_telegram_callback_data():
    menus = [group_menu(BY_CATEGORY, 2026, 12, [(c.value, 1) for c in Category]),
             group_menu(BY_PAYMENT_METHOD, 2026, 12, [(p.value, 1) for p in PaymentMethod] + [(None, 1)])]
    assert all(len(b["callback_data"].encode()) <= 64 for m in menus for b in _picker_buttons(m))


# --- /metodos -------------------------------------------------------------

def test_metodos_shows_the_payment_methods_of_the_month(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("metodos", "octubre 2026"))
    assert "octubre 2026" in tg.sent[-1][1] and "Elige un método de pago" in tg.sent[-1][1]
    buttons = _picker_buttons(tg.markups[-1])
    assert [(b["text"], b["callback_data"]) for b in buttons] == [("💳Tarjeta (1)", "m:2026-10:💳Tarjeta")]


def test_metodos_with_a_bad_argument_explains(commands):
    tg, _, _, handler = commands
    handler.handle(cmd("metodos", "hola"))
    assert "No entendí el mes. Prueba /metodos" in tg.sent[-1][1]


def test_tapping_a_payment_method_lists_its_expenses_with_their_category(commands):
    tg, _, _, handler = commands
    handler.by_payment_method.handle(ev(data="m:2026-10:💳Tarjeta", message_id=600))
    text = tg.sent[-1][1]
    assert "💳Tarjeta" in text and "20/10" in text and "PEN 23.60" in text and "🥬Viveres" in text
    assert tg.markup_edits[-1] == (600, group_menu(BY_PAYMENT_METHOD, 2026, 10, [("💳Tarjeta", 1)]))


def test_expenses_without_payment_method_get_their_own_button(commands):
    tg, store, _, handler = commands
    [expense] = store.month_expenses(2026, 10, "category", "🥬Viveres")
    store.update_fields(expense.id, payment_method=None)
    handler.handle(cmd("metodos", "octubre 2026"))
    [button] = _picker_buttons(tg.markups[-1])
    assert (button["text"], button["callback_data"]) == ("Sin método (1)", "m:2026-10:")
    handler.by_payment_method.handle(ev(data="m:2026-10:", message_id=600))
    assert "Sin método" in tg.sent[-1][1] and "PEN 23.60" in tg.sent[-1][1]


def test_consumer_routes_metodos_taps_to_the_payment_lister(sqs_queue, saved):
    sqs, url = sqs_queue
    tg, store, _, editor = saved
    sqs.send_message(QueueUrl=url, MessageBody=ev(data="m:2026-10:💳Tarjeta").to_json())
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, editor=editor, commands=CommandHandler(tg, store), wait_seconds=1).poll_once()
    assert count(sqs, url) == 0 and "PEN 23.60" in tg.sent[-1][1] and "🥬Viveres" in tg.sent[-1][1]


def test_consumer_routes_gastos_taps_to_the_lister(sqs_queue, saved):
    sqs, url = sqs_queue
    tg, store, _, editor = saved
    sqs.send_message(QueueUrl=url, MessageBody=ev(data="g:2026-10:🥬Viveres").to_json())
    proc = ReceiptProcessor(tg, ollama([]), store)
    QueueConsumer(sqs, url, proc, editor=editor, commands=CommandHandler(tg, store), wait_seconds=1).poll_once()
    assert count(sqs, url) == 0 and "PEN 23.60" in tg.sent[-1][1]
