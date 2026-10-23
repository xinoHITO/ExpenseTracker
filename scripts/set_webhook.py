"""Register (or inspect) the Telegram webhook. Standard library only.

    python scripts/set_webhook.py set  <FUNCTION_URL>   # uses TELEGRAM_BOT_TOKEN, WEBHOOK_SECRET
    python scripts/set_webhook.py info
    python scripts/set_webhook.py delete
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request


def call(method: str, **params) -> dict:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in {"set", "info", "delete"}:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "set":
        if len(sys.argv) != 3:
            sys.exit("usage: set_webhook.py set <FUNCTION_URL>")
        result = call(
            "setWebhook",
            url=sys.argv[2],
            secret_token=os.environ["WEBHOOK_SECRET"],
            allowed_updates=["message"],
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
