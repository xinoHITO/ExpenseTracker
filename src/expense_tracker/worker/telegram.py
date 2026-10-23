"""The two Bot API calls the worker needs: download a file, send a message."""

from __future__ import annotations

import httpx

API = "https://api.telegram.org"


class TelegramError(Exception):
    pass


class TelegramFileGone(TelegramError):
    """The file can no longer be downloaded (expired or invalid file_id).
    Retrying will not help."""


class TelegramClient:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self._token = token
        self._http = client or httpx.Client(timeout=30)

    def _call(self, method: str, **params) -> dict:
        resp = self._http.post(f"{API}/bot{self._token}/{method}", json=params)
        data = resp.json()
        if not data.get("ok"):
            desc = data.get("description", resp.text)
            if method == "getFile" and resp.status_code == 400:
                raise TelegramFileGone(desc)
            raise TelegramError(f"{method} failed: {desc}")
        return data["result"]

    def download_file(self, file_id: str) -> bytes:
        info = self._call("getFile", file_id=file_id)
        resp = self._http.get(f"{API}/file/bot{self._token}/{info['file_path']}")
        resp.raise_for_status()
        return resp.content

    def send_message(self, chat_id: int, text: str, reply_to: int | None = None) -> None:
        params: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_to is not None:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        self._call("sendMessage", **params)
