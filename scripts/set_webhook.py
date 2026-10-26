"""Register (or inspect) the Telegram webhook. Standard library only.

    python scripts/set_webhook.py set  <FUNCTION_URL>   # uses TELEGRAM_BOT_TOKEN, WEBHOOK_SECRET
    python scripts/set_webhook.py info
    python scripts/set_webhook.py delete
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


def call(method: str, **params) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        # Telegram explains what is wrong in the body; show it instead of a traceback.
        body = exc.read().decode(errors="replace")
        sys.exit(f"Telegram answered HTTP {exc.code}: {body}")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in {"set", "info", "delete"}:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "set":
        if len(sys.argv) != 3:
            sys.exit("usage: set_webhook.py set <FUNCTION_URL>")
        if not sys.argv[2].startswith("https://"):
            sys.exit("the URL must start with https:// (copy WebhookUrl from the stack outputs)")
        secret = os.environ.get("WEBHOOK_SECRET", "")
        if not secret or not all(c.isascii() and (c.isalnum() or c in "_-") for c in secret):
            sys.exit("WEBHOOK_SECRET must be set and use only letters, digits, _ and -")
        result = call(
            "setWebhook",
            url=sys.argv[2],
            secret_token=os.environ["WEBHOOK_SECRET"],
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=False,
            max_connections=2,
        )
    elif cmd == "info":
        result = call("getWebhookInfo")
    else:
        result = call("deleteWebhook")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
