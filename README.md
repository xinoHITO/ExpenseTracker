# Expense tracker

Send a photo of a receipt to your Telegram bot. A local AI model on a home
machine reads the total, merchant, date and payment method, stores the expense in
a home database, and the bot replies with what it recorded. Only the receipt total
is stored, not line items.

```
Telegram ──webhook──▶ Lambda Function URL ──▶ SQS queue (+ dead-letter queue)
                      (checks secret + user)       ▲ long-poll, outbound only
                                                   │
                       Home worker ────────────────┘
                       ├─ downloads the photo from Telegram
                       ├─ Ollama, two steps: vision model transcribes the receipt,
                       │  then text → JSON (validated with Pydantic); dates parsed in code
                       ├─ SQLite / Postgres
                       └─ replies on Telegram
```

The AWS side uses only always-free services (Lambda, SQS, IAM, a few CloudWatch
alarms, SNS email, one budget). Queue messages carry only Telegram ids and
short texts (receipt jobs, button taps and edit replies, bot commands), so no
image is ever stored in AWS. The worker only makes outbound connections, so
your home network needs no open ports.

Bot commands (answered by the worker through the same queue):
`/mes [mes]` monthly summary by category, `/gastos [mes]` pick a category from
buttons and list each of its expenses, `/metodos [mes]` the same by payment method,
`/pago 12.50 [vendedor]` cash expense without a photo, `/cancelar` close an open edit.
`/start` and `/help` are answered by the Lambda straight away, without the worker.
Details in [SETUP.md](SETUP.md#commands).

Production runs the worker on a Mac mini; a Windows PC with an RTX 2060 (6 GB) is
used for development and testing. Each worker has its own database.

## Layout

| Path | What it is |
|---|---|
| `src/expense_tracker/messages.py` | Queue message types shared by both sides: receipt job, edit event, command event |
| `src/expense_tracker/webhook/handler.py` | Lambda handler (stdlib + boto3 only); answers `/start` and `/help` |
| `src/expense_tracker/worker/main.py`, `consumer.py` | Worker entry point and SQS consumer that routes each message type |
| `src/expense_tracker/worker/processor.py` | Receipt pipeline: download, prepare image, extract, store, reply |
| `src/expense_tracker/worker/extractor.py`, `schema.py` | Ollama extractor (two-step or single) and the Pydantic receipt schema |
| `src/expense_tracker/worker/dates.py`, `currency.py` | Date parsing and currency symbol → ISO code, done in code |
| `src/expense_tracker/worker/editor.py` | Edit button flow and typed-value prompts |
| `src/expense_tracker/worker/commands.py`, `report.py`, `listing.py`, `payments.py` | `/mes`, `/gastos`, `/metodos`, `/pago` |
| `src/expense_tracker/worker/db.py`, `cli.py` | Database models and store; the `expense-db` admin CLI |
| `infra/template.yaml` | AWS SAM template: function, queues, worker IAM user, alarms, $1 budget |
| `scripts/set_webhook.py` | Registers the Function URL with Telegram |
| `deploy/com.expensetracker.worker.plist` | macOS LaunchAgent for the worker (production Mac mini) |
| `deploy/start-worker.command` | macOS double-click launcher for the worker |
| `deploy/expense-worker.service` | systemd unit for a Linux worker |
| `tests/` | Tests (SQS mocked with moto, Ollama and Telegram mocked) |

## Setup

Step-by-step version with macOS, Linux and Windows commands: [SETUP.md](SETUP.md). Summary:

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

### 3. Worker (Mac mini, or any PC)
1. Install [Ollama](https://ollama.com) and pull a vision model. Pick one that fits your GPU:
   ```bash
   ollama pull qwen2.5vl:3b    # ~3 GB, about 9 s per receipt on an RTX 2060
   ```
   Larger models such as `qwen3-vl:4b` read better but were much slower in testing
   (about 190 s per receipt on 6 GB VRAM).
2. Install the worker (macOS/Linux shown; on macOS use a Homebrew Python, see SETUP.md):
   ```bash
   python3 -m venv .venv && . .venv/bin/activate
   pip install -e ".[worker]"           # add ,postgres for Postgres
   cp .env.example .env                 # fill in token, QUEUE_URL, worker keys
   ```
   Useful `.env` settings: `OLLAMA_NUM_CTX` (default 4096) keeps the model small enough
   to stay on a 6 GB GPU; `MAX_IMAGE_SIDE` (default 1024) trades speed for small-print
   accuracy; `DEBUG_MODE=true` prints token counts.
3. Try the model on a receipt photo before going live:
   ```bash
   expense-db try ~/receipt.jpg
   ```
4. Run it: `expense-worker`. To keep it running, use the LaunchAgent
   `deploy/com.expensetracker.worker.plist` on macOS, `deploy/expense-worker.service`
   on Linux, or Task Scheduler on Windows (see SETUP.md 3.6).

## Using it

- Send a receipt photo (or an image file). Add a caption like "taxi" to hint the category.
- The bot answers "🧾 Recibido, procesando…" straight away (bot replies are in
  Spanish), then the parsed result once the worker has run. Anything doubtful (no
  date, no total, low confidence, a photo you already sent) is saved and flagged with ⚠️.
- Tap **Edit** on a result to fix the merchant, total, date, category or payment
  method. Category and method are picked from buttons; the rest you type after the
  bot's prompt. A manual edit clears the ⚠️ flag.
- No receipt? `/pago 12.50 taxi` records a cash payment for today.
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

- Deleting an expense from Telegram.
- Keeping a copy of each original photo on the home server.
- Dashboards (Grafana or Metabase on the home DB) and CSV export.
