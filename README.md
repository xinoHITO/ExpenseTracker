# Expense tracker

Send a photo of a receipt to your Telegram bot. A local AI model on your home
PC reads it and stores the expense in your home database, then the bot replies
with what it recorded.

```
Telegram ──webhook──▶ Lambda Function URL ──▶ SQS queue (+ dead-letter queue)
                      (checks secret + user)       ▲ long-poll, outbound only
                                                   │
                       Home worker PC ─────────────┘
                       ├─ downloads the photo from Telegram
                       ├─ Ollama: vision model reads the text, then JSON (validated with Pydantic)
                       ├─ SQLite / Postgres
                       └─ replies on Telegram
```

The AWS side uses only always-free services (Lambda, SQS, IAM, a few CloudWatch
alarms, SNS email, one budget). The queue message carries only Telegram ids, so
no image is ever stored in AWS. The worker only makes outbound connections, so
your home network needs no open ports.

Bot commands (answered by the worker through the same queue):
`/mes [mes]` monthly summary by category, `/gastos [mes]` pick a category from
buttons and list each of its expenses, `/metodos [mes]` the same by payment method, `/pago 12.50 [vendedor]` cash expense
without a photo, `/cancelar` close an open edit. Details in [SETUP.md](SETUP.md#commands).

## Layout

| Path | What it is |
|---|---|
| `src/expense_tracker/messages.py` | The queue message, shared by both sides |
| `src/expense_tracker/webhook/handler.py` | Lambda handler (stdlib + boto3 only) |
| `src/expense_tracker/worker/` | Home worker: SQS consumer, Telegram client, image prep, Ollama extractor, DB |
| `infra/template.yaml` | AWS SAM template: function, queues, worker IAM user, alarms, $1 budget |
| `scripts/set_webhook.py` | Registers the Function URL with Telegram |
| `deploy/expense-worker.service` | systemd unit for the worker PC |
| `tests/` | Tests (SQS mocked with moto, Ollama and Telegram mocked) |

## Setup

Step-by-step version with Windows and Linux commands: [SETUP.md](SETUP.md). Summary:

### 1. Telegram bot
1. Talk to [@BotFather](https://t.me/BotFather), run `/newbot`, keep the token.
2. Find your own user id, for example by messaging [@userinfobot](https://t.me/userinfobot).

### 2. AWS (once)
Prerequisites: [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html) and credentials for your own account.

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # your webhook secret
sam build -t infra/template.yaml
sam deploy --guided            # stack name e.g. expense-tracker, region e.g. us-east-1
```

The guided deploy asks for `TelegramWebhookSecret`, `AllowedUserIds` (your
Telegram id), and `AlarmEmail`. Confirm the SNS subscription email AWS sends
you, or you won't get alarms. The stack outputs `WebhookUrl`, `QueueUrl` and
`WorkerUserName`.

Then, in the IAM console, open the worker user → *Security credentials* →
*Create access key*. Those keys go only on the worker PC.

Register the webhook:

```bash
TELEGRAM_BOT_TOKEN=... WEBHOOK_SECRET=... python scripts/set_webhook.py set <WebhookUrl>
```

What the template sets up for you, so billing stays at $0:
- Lambda 128 MB, 10 s timeout, logs kept 7 days.
- Requests without the Telegram secret header are rejected before any work.
- SQS long polling (20 s): about 130K requests a month against a 1M allowance.
- Alarms by email: a receipt waiting over 2 h (worker offline), anything in the
  dead-letter queue, runaway polling, and a flood of webhook calls.
- A monthly $1 cost budget that emails you on the first cent.

Also turn on MFA for the root user and, optionally, Cost Anomaly Detection.

### 3. Worker PC
1. Install [Ollama](https://ollama.com) and pull a vision model. Pick one that fits your GPU:
   ```bash
   ollama pull qwen2.5vl:3b    # ~3 GB; also consider qwen3-vl:4b or gemma3:4b (see SETUP.md)
   ```
2. Install the worker:
   ```bash
   python -m venv .venv && . .venv/bin/activate
   pip install -e ".[worker]"           # add ,postgres for Postgres
   cp .env.example .env                 # fill in token, QUEUE_URL, worker keys
   ```
3. Try the model on a receipt photo before going live:
   ```bash
   expense-db try ~/receipt.jpg
   ```
4. Run it: `expense-worker`, or install `deploy/expense-worker.service` to run it as a service.

## Using it

- Send a receipt photo (or an image file). Add a caption like "taxi" to hint the category.
- The bot answers "Received, processing…" straight away, then the parsed result
  once the worker has run. Anything doubtful (no date, no total,
  low confidence, a photo you already sent) is saved and flagged with ⚠️.
- If the worker PC is off, receipts wait in SQS for up to 14 days.
- `expense-db recent` lists the latest expenses; `expense-db month 2026-10` totals by category.

## How failures are handled

| What happens | Result |
|---|---|
| SQS delivers the same message twice | Unique `update_id` in the DB; stored once, one reply |
| Model returns invalid JSON | One retry, then the job is retried by SQS |
| Job fails 3 times | Moved to the dead-letter queue, recorded in `failed_jobs`, you get a message and an email alarm |
| Photo can't be downloaded anymore / not an image | Recorded in `failed_jobs`, you get a message, job dropped |

## Development

```bash
pip install -e ".[dev]"
pytest
```

## Not built yet

- Inline buttons on the reply (✅ OK / ✏️ category / 🗑 delete) and `/month` in the bot.
- Keeping a copy of each original photo on the home server.
- Dashboards (Grafana or Metabase on the home DB) and CSV export.
