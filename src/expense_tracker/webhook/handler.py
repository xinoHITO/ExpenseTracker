"""AWS Lambda handler behind a Lambda Function URL, registered as the Telegram webhook.

It does as little as possible: authenticate the request, pick the photo out of
the update, put a small job on SQS and acknowledge the user. All heavy work
happens on the home worker.

Environment variables:
    QUEUE_URL         SQS queue URL (set by the SAM template)
    WEBHOOK_SECRET    must match the secret_token passed to setWebhook
    ALLOWED_USER_IDS  comma-separated Telegram user ids allowed to use the bot

Only the standard library and boto3 (bundled in the Lambda runtime) are used.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
from typing import Any

from expense_tracker.messages import CommandEvent, EditEvent, ReceiptJob

log = logging.getLogger()
log.setLevel(logging.INFO)

IMAGE_MIME_PREFIX = "image/"
HELP_TEXT = (
    "Envíame una foto de un recibo y registraré el gasto.\n"
    "Consejo: puedes añadir un texto a la foto, por ejemplo una categoría (\"comida\") o el metodo de pago (yape,plin,tarjeta), y lo tendré en cuenta.\n\n"
    "Comandos:\n"
    "/mes [mes] — resumen del mes por categoría\n"
    "/gastos [mes] — elige una categoría y te muestro cada gasto\n"
    "/metodos [mes] — elige un método de pago y te muestro cada gasto\n"
    "/pago 12.50 [vendedor] — registra un pago en efectivo sin foto\n"
    "/cancelar — cancela la edición abierta"
)

# Replaces the tapped button until the worker finishes; taps on it ("noop") are ignored.
PROCESSING_MARKUP = {"inline_keyboard": [[{"text": "⏳ Procesando…", "callback_data": "noop"}]]}

# Commands whose answer takes a while get an instant acknowledgement from the Lambda itself.
COMMAND_ACKS = {"mes": "⏳ Procesando reporte del mes…",
                "gastos": "⏳ Buscando categorías…",
                "metodos": "⏳ Buscando métodos de pago…",
                "pago": "⏳ Procesando pago..."
                }

_sqs = None


def _sqs_client():
    global _sqs
    if _sqs is None:
        import boto3

        _sqs = boto3.client("sqs")
    return _sqs


def _allowed_user_ids() -> set[int]:
    raw = os.environ.get("ALLOWED_USER_IDS", "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


def _response(status: int, body: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body or {}),
    }


def _reply(chat_id: int, text: str, reply_to: int | None = None) -> dict[str, Any]:
    """Answer through the webhook response itself, which Telegram executes as a
    Bot API call. This saves an outbound HTTPS request from the Lambda."""
    payload: dict[str, Any] = {"method": "sendMessage", "chat_id": chat_id, "text": text}
    if reply_to is not None:
        payload["reply_parameters"] = {"message_id": reply_to}
    return _response(200, payload)


def _parse_body(event: dict[str, Any]) -> dict[str, Any]:
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    return json.loads(body)


def extract_job(update: dict[str, Any]) -> ReceiptJob | None:
    """Return a job for a photo (or an image sent as a file), else None."""
    message = update.get("message") or update.get("edited_message")
    if not message:
        return None

    file_id = file_unique_id = None
    if message.get("photo"):
        # Telegram sends several sizes; the last one is the largest.
        largest = message["photo"][-1]
        file_id, file_unique_id = largest["file_id"], largest["file_unique_id"]
    elif (doc := message.get("document")) and str(doc.get("mime_type", "")).startswith(
        IMAGE_MIME_PREFIX
    ):
        file_id, file_unique_id = doc["file_id"], doc["file_unique_id"]

    if not file_id:
        return None

    return ReceiptJob(
        update_id=update["update_id"],
        chat_id=message["chat"]["id"],
        message_id=message["message_id"],
        user_id=message["from"]["id"],
        file_id=file_id,
        file_unique_id=file_unique_id,
        caption=message.get("caption"),
        sent_at=message.get("date"),
    )


def extract_edit(update: dict[str, Any]) -> EditEvent | None:
    """A tap on a button of one of our messages, or a typed message that may be the value being asked for."""
    if cq := update.get("callback_query"):
        message = cq.get("message") or {}
        if not cq.get("data") or not message:
            return None
        return EditEvent(
            update_id=update["update_id"],
            chat_id=message["chat"]["id"],
            user_id=cq["from"]["id"],
            kind="button",
            message_id=message["message_id"],
            data=cq["data"],
        )
    message = update.get("message") or {}
    text = message.get("text") or ""
    if text and not text.startswith("/"):
        # Plain text could be the answer to a "send me the new total" prompt. Only the worker's
        # database knows whether one is open, so the worker decides what to do with it.
        return EditEvent(
            update_id=update["update_id"],
            chat_id=message["chat"]["id"],
            user_id=message["from"]["id"],
            kind="reply",
            message_id=message["message_id"],
            text=text,
            reply_to_message_id=(message.get("reply_to_message") or {}).get("message_id"),
        )
    return None


def extract_command(update: dict[str, Any]) -> CommandEvent | None:
    """A slash command for the worker. /start and /help are answered by the Lambda itself."""
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    if not text.startswith("/"):
        return None
    head, _, args = text.partition(" ")
    command = head[1:].split("@")[0].lower()  # "/mes@my_bot" in groups
    if not command or command in ("start", "help"):
        return None
    return CommandEvent(
        update_id=update["update_id"],
        chat_id=message["chat"]["id"],
        user_id=message["from"]["id"],
        message_id=message["message_id"],
        command=command,
        args=args.strip(),
    )


def _enqueue(body: str, update_id: int) -> bool:
    try:
        _sqs_client().send_message(QueueUrl=os.environ["QUEUE_URL"], MessageBody=body)
    except Exception:
        # Non-2xx makes Telegram redeliver the update later.
        log.exception("failed to enqueue update %s", update_id)
        return False
    log.info("enqueued update %s", update_id)
    return True


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    expected = os.environ.get("WEBHOOK_SECRET", "")
    provided = headers.get("x-telegram-bot-api-secret-token", "")
    if not expected or not hmac.compare_digest(provided, expected):
        # Reject before parsing anything, so random traffic costs almost nothing.
        return _response(401)
    try:
        update = _parse_body(event)
    except (ValueError, UnicodeDecodeError):
        return _response(400)

    callback = update.get("callback_query")
    message = update.get("message") or update.get("edited_message") or {}
    sender = ((callback or message).get("from") or {}).get("id")
    chat_id = (message.get("chat") or {}).get("id")

    if sender not in _allowed_user_ids():
        # 200 so Telegram does not retry; say nothing to strangers.
        log.info("ignoring update %s from user %s", update.get("update_id"), sender)
        return _response(200)

    job = extract_job(update)
    #2nd flow: user is editing an existing receipt
    if job is None and (edit := extract_edit(update)) is not None:
        if callback and edit.data == "noop":
            # Tap on the "Procesando…" label: nothing to do.
            return _response(200, {"method": "answerCallbackQuery", "callback_query_id": callback["id"]})
        #enqueue failed ... we bail out
        if not _enqueue(edit.to_json(), edit.update_id):
            return _response(500)
        if callback:
            # The response is one Bot API call that Telegram runs for us: swap the tapped button
            # for a "Procesando…" label. The worker restores a keyboard when it finishes.
            return _response(
                200,
                {
                    "method": "editMessageReplyMarkup",
                    "chat_id": edit.chat_id,
                    "message_id": edit.message_id,
                    "reply_markup": PROCESSING_MARKUP,
                },
            )
        #enqueue succeded! we're done so we send an OK response... the worker will consume the enqueued message later
        return _response(200)
    
    #3rd flow: a slash command (/mes, /gastos, /metodos, /pago, /cancelar) the worker answers
    if job is None and (command := extract_command(update)) is not None:
        if not _enqueue(command.to_json(), command.update_id):
            return _response(500)
        if ack := COMMAND_ACKS.get(command.command):
            return _reply(command.chat_id, ack, command.message_id)
        return _response(200)

    #User only sent text without any photo...
    if job is None:
        text = (message.get("text") or "").strip()
        #we check if the user is valid...
        if chat_id is not None:
            #just respond with the bot's inner commands from telegram
            if text.startswith("/start") or text.startswith("/help"):
                return _reply(chat_id, HELP_TEXT)
            #let's ask him for a photo!
            else:
                return _reply(chat_id, "Por favor, envíame una foto de un recibo.", message.get("message_id"))
        #not a valid user... just send an OK response and ignore
        return _response(200)

    #1st flow: received a new receipt photo. We'll send that to AWS queue.
    #we check if the queue succeded or not
    if not _enqueue(job.to_json(), job.update_id):
        #enqueue failed response and bail out
        return _response(500)
    else:
        #enqueue succeded! respond with a "received" message
        return _reply(job.chat_id, "🧾 Recibido, procesando…", job.message_id)
