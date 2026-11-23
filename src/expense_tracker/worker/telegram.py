"""The Bot API calls the worker needs: download a file, send and edit messages."""

from __future__ import annotations

import logging
import time

import httpx

API = "https://api.telegram.org"

log = logging.getLogger(__name__)

# Connecting can fail now and then (e.g. a TLS handshake that times out). Those errors happen
# before the request reaches Telegram, so retrying them can never send a message twice.
# Errors after the request left (read timeouts) are not retried here: Telegram may have
# acted on it already.
RETRY_DELAYS = (1, 3, 8)  # seconds between attempts: 4 attempts, ~12 s in the worst case
TIMEOUT = httpx.Timeout(30, connect=10)


class TelegramError(Exception):
    pass


class TelegramFileGone(TelegramError):
    """The file can no longer be downloaded (expired or invalid file_id).
    Retrying will not help."""


class TelegramClient:
    def __init__(self, token: str, client: httpx.Client | None = None, retry_delays: tuple[float, ...] = RETRY_DELAYS):
        self._token = token
        self._http = client or httpx.Client(timeout=TIMEOUT)
        self._retry_delays = retry_delays

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        for delay in self._retry_delays:
            try:
                return self._http.request(method, url, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                log.warning("could not connect to Telegram (%s); retrying in %s s", exc, delay)
                time.sleep(delay)
        return self._http.request(method, url, **kwargs)  # last attempt: errors go to the caller

    def _call(self, method: str, **params) -> dict:
        resp = self._request("POST", f"{API}/bot{self._token}/{method}", json=params)
        data = resp.json()
        if not data.get("ok"):
            desc = data.get("description", resp.text)
            if method == "getFile" and resp.status_code == 400:
                raise TelegramFileGone(desc)
            raise TelegramError(f"{method} failed: {desc}")
        return data["result"]

    def download_file(self, file_id: str) -> bytes:
        info = self._call("getFile", file_id=file_id)
        resp = self._request("GET", f"{API}/file/bot{self._token}/{info['file_path']}")
        resp.raise_for_status()
        return resp.content

    def send_message(
        self, chat_id: int, text: str, reply_to: int | None = None, reply_markup: dict | None = None
    ) -> int:
        """Send a message and return its message id."""
        params: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_to is not None:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return self._call("sendMessage", **params)["message_id"]

    def edit_message(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        params: dict = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        self._edit("editMessageText", **params)

    def edit_markup(self, chat_id: int, message_id: int, reply_markup: dict) -> None:
        self._edit("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)

    def _edit(self, method: str, **params) -> None:
        try:
            self._call(method, **params)
        except TelegramError as exc:
            # Tapping a button twice re-sends identical content, which Telegram rejects.
            if "message is not modified" not in str(exc):
                raise
