"""SQS long-polling loop."""

from __future__ import annotations

import json
import logging
import threading

from expense_tracker.messages import CommandEvent, EditEvent, parse_job

from .commands import CommandHandler
from .editor import ExpenseEditor
from .processor import PermanentJobError, ReceiptProcessor

log = logging.getLogger(__name__)


class QueueConsumer:
    def __init__(
        self,
        sqs,
        queue_url: str,
        processor: ReceiptProcessor,
        editor: ExpenseEditor | None = None,
        commands: CommandHandler | None = None,
        wait_seconds: int = 20,
        max_receive_count: int = 3,
    ):
        self.sqs = sqs
        self.queue_url = queue_url
        self.processor = processor
        self.editor = editor
        self.commands = commands
        self.wait_seconds = wait_seconds
        self.max_receive_count = max_receive_count
        self.stopping = threading.Event()

    def poll_once(self) -> int:
        """Receive and handle up to one message. Returns how many were handled."""
        resp = self.sqs.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=1,  # one receipt at a time: the model is the bottleneck
            WaitTimeSeconds=self.wait_seconds,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        messages = resp.get("Messages", [])
        for msg in messages:
            self._handle(msg)
        return len(messages)

    def _delete(self, msg: dict) -> None:
        self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=msg["ReceiptHandle"])
    
    #here we parse the SQS queue messages one by one
    def _handle(self, msg: dict) -> None:
        attempts = int(msg.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        try:
            job = parse_job(msg["Body"])
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            log.error("dropping malformed message %s: %s", msg.get("MessageId"), exc)
            self._delete(msg)
            return

        #2nd flow: the user pressed a button: a /gastos category, or an edit button of a receipt
        if isinstance(job, EditEvent):
            lister = self.commands.lister if self.commands is not None else None
            handler = lister if lister is not None and lister.handles(job) else self.editor
            self._handle_event(msg, job, handler, attempts)
            return
        #3rd flow: the user input a command (/mes, /gastos, /pago, /cancelar)
        if isinstance(job, CommandEvent):
            self._handle_event(msg, job, self.commands, attempts)
            return
        #1st flow: the user sent a photo of a receipt. We'll parse this with AI and save it in the DB
        try:
            self.processor.process(job)
        except PermanentJobError as exc:
            log.warning("update %s failed permanently: %s", job.update_id, exc)
            self.processor.store.record_failure(job, str(exc), attempts)
            self.processor.notify_failure(job, str(exc))
            self._delete(msg)
            return
        except Exception as exc:
            log.exception("update %s failed (attempt %d/%d)", job.update_id, attempts, self.max_receive_count)
            if attempts >= self.max_receive_count:
                # SQS moves it to the dead-letter queue after this receive; tell the user now.
                self.processor.store.record_failure(job, repr(exc), attempts)
                self.processor.notify_failure(job, "el procesamiento falló varias veces y se movió a la cola de errores")
            # Leave the message: it reappears after the visibility timeout.
            return

        # Delete the SQS queue message only after the expense is safely in the database.
        self._delete(msg)

    def _handle_event(self, msg: dict, event: EditEvent | CommandEvent, handler, attempts: int) -> None:
        """Edits and commands: run the handler, delete the message only when it succeeded."""
        try:
            if handler is not None:
                handler.handle(event)
        except Exception:
            # Leave it for a retry; after the last attempt SQS moves it to the dead-letter queue.
            log.exception("%s %s failed (attempt %d/%d)", type(event).__name__, event.update_id, attempts, self.max_receive_count)
            return
        self._delete(msg)

    def run(self) -> None:
        log.info("polling %s", self.queue_url)
        while not self.stopping.is_set():
            try:
                messages_handled = self.poll_once() # This holds for 20 seconds via AWS
                if messages_handled == 0:
                    # The queue is empty. Give the CPU/Network hardware a brief 5-second 
                    # break to completely clear the network stack and drop to low power.
                    self.stopping.wait(5) 
            except Exception:
                log.exception("error while polling SQS; retrying in 30 s")
                self.stopping.wait(30)

    def stop(self) -> None:
        self.stopping.set()
