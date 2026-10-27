import json

import boto3
import pytest
from moto import mock_aws

from expense_tracker.messages import ReceiptJob, parse_job
from expense_tracker.webhook import handler

SECRET = "s" * 40


def make_event(update: dict, secret: str = SECRET) -> dict:
    return {
        "headers": {"X-Telegram-Bot-Api-Secret-Token": secret, "content-type": "application/json"},
        "body": json.dumps(update),
        "isBase64Encoded": False,
    }


def photo_update(user_id: int = 42) -> dict:
    return {
        "update_id": 555,
        "message": {
            "message_id": 9,
            "date": 1_760_000_000,
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "caption": "taxi",
            "photo": [
                {"file_id": "small", "file_unique_id": "u-small", "width": 90},
                {"file_id": "large", "file_unique_id": "u-large", "width": 1280},
            ],
        },
    }


@pytest.fixture
def queue(monkeypatch):
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="receipts")["QueueUrl"]
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        monkeypatch.setenv("QUEUE_URL", url)
        monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
        monkeypatch.setenv("ALLOWED_USER_IDS", "42, 77")
        monkeypatch.setattr(handler, "_sqs", sqs)
        yield sqs, url


def received(sqs, url) -> list[dict]:
    return sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10).get("Messages", [])


def test_photo_is_enqueued_with_largest_size(queue):
    sqs, url = queue
    resp = handler.lambda_handler(make_event(photo_update()), None)

    assert resp["statusCode"] == 200
    reply = json.loads(resp["body"])
    assert reply["method"] == "sendMessage" and reply["chat_id"] == 42

    [msg] = received(sqs, url)
    job = ReceiptJob.from_json(msg["Body"])
    assert (job.update_id, job.file_id, job.file_unique_id, job.caption) == (555, "large", "u-large", "taxi")


def test_wrong_secret_is_rejected(queue):
    sqs, url = queue
    resp = handler.lambda_handler(make_event(photo_update(), secret="nope"), None)
    assert resp["statusCode"] == 401
    assert received(sqs, url) == []


def test_unknown_user_is_ignored_silently(queue):
    sqs, url = queue
    resp = handler.lambda_handler(make_event(photo_update(user_id=999)), None)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"]) == {}
    assert received(sqs, url) == []


def test_image_document_is_accepted(queue):
    sqs, url = queue
    update = photo_update()
    del update["message"]["photo"]
    update["message"]["document"] = {"file_id": "doc", "file_unique_id": "u-doc", "mime_type": "image/jpeg"}
    handler.lambda_handler(make_event(update), None)
    [msg] = received(sqs, url)
    assert ReceiptJob.from_json(msg["Body"]).file_id == "doc"


def test_text_message_gets_help_and_no_job(queue):
    sqs, url = queue
    update = {"update_id": 1, "message": {"message_id": 1, "from": {"id": 77}, "chat": {"id": 77}, "text": "/start"}}
    resp = handler.lambda_handler(make_event(update), None)
    assert "recibo" in json.loads(resp["body"])["text"]
    assert received(sqs, url) == []


def test_queue_failure_returns_500_so_telegram_retries(queue, monkeypatch):
    monkeypatch.setenv("QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123456789012/missing")
    resp = handler.lambda_handler(make_event(photo_update()), None)
    assert resp["statusCode"] == 500


def test_button_tap_is_enqueued_and_acknowledged(queue):
    sqs, url = queue
    update = {
        "update_id": 8,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 42},
            "data": "e:5",
            "message": {"message_id": 30, "chat": {"id": 42}},
        },
    }
    resp = handler.lambda_handler(make_event(update), None)
    assert json.loads(resp["body"]) == {"method": "answerCallbackQuery", "callback_query_id": "cb1"}
    [msg] = received(sqs, url)
    event = parse_job(msg["Body"])
    assert event.kind == "button" and event.data == "e:5" and event.message_id == 30


def tap(data: str = "e:5") -> dict:
    return {
        "update_id": 8,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 42},
            "data": data,
            "message": {"message_id": 30, "chat": {"id": 42}},
        },
    }


def test_tap_shows_processing_label_before_enqueueing(queue, monkeypatch):
    sqs, url = queue
    calls = []
    monkeypatch.setattr(handler, "_telegram_call", lambda method, **p: calls.append((method, p, len(received(sqs, url)))))
    handler.lambda_handler(make_event(tap()), None)
    [(method, params, queued_at_call)] = calls
    assert method == "editMessageReplyMarkup" and params["message_id"] == 30
    assert params["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "noop"
    assert queued_at_call == 0  # label first, queue second


def test_tap_on_processing_label_does_nothing(queue, monkeypatch):
    sqs, url = queue
    monkeypatch.setattr(handler, "_telegram_call", lambda *a, **k: pytest.fail("should not edit"))
    resp = handler.lambda_handler(make_event(tap("noop")), None)
    assert json.loads(resp["body"])["method"] == "answerCallbackQuery"
    assert received(sqs, url) == []


def test_telegram_call_without_token_is_skipped(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    handler._telegram_call("editMessageReplyMarkup", chat_id=1)  # must not raise or hit the network


def test_reply_text_is_enqueued_as_edit(queue):
    sqs, url = queue
    update = {
        "update_id": 9,
        "message": {
            "message_id": 31,
            "from": {"id": 42},
            "chat": {"id": 42},
            "text": "Tambo",
            "reply_to_message_id": 0,
            "reply_to_message": {"message_id": 30},
        },
    }
    handler.lambda_handler(make_event(update), None)
    [msg] = received(sqs, url)
    event = parse_job(msg["Body"])
    assert event.kind == "reply" and event.text == "Tambo" and event.reply_to_message_id == 30


def test_button_tap_from_unknown_user_is_ignored(queue):
    sqs, url = queue
    update = {"update_id": 10, "callback_query": {"id": "x", "from": {"id": 5}, "data": "e:1", "message": {"message_id": 1, "chat": {"id": 5}}}}
    resp = handler.lambda_handler(make_event(update), None)
    assert resp["statusCode"] == 200 and received(sqs, url) == []
