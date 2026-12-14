# Setup guide

Three parts: Telegram bot (5 min), AWS (20 min), worker PC (20 min plus the model download).
Do them in this order. Commands for the worker are given for Linux/macOS and Windows (PowerShell).

---

## Part 1: Telegram bot

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and username.
   Save the **bot token** it gives you (looks like `123456:ABC...`). Treat it like a password.
2. Send any message to **@userinfobot**. It replies with your numeric **user id**. Save it.
3. Generate a **webhook secret** (any long random string) on your computer:
   ```
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```
   Save it. You'll use the same value in AWS and when registering the webhook.

---

## Part 2: AWS

You only need the deploy tools on one computer (can be the worker PC). Nothing runs on it afterwards.

### 2.1 Protect the account first (console, 5 min)
1. Sign in as root, open **IAM → Security credentials** and turn on **MFA**.
2. Create a day-to-day user for deploying: **IAM → Users → Create user**, e.g. `deployer`,
   attach the policy **AdministratorAccess** (this is your own personal account; you can
   remove the user later), then **Security credentials → Create access key → CLI**. Save both values.
   Don't use root keys for anything.

### 2.2 Install the tools
- **AWS CLI v2**: https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html
- **AWS SAM CLI**: https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html
- **Python 3.11+** (the same one you'll use for the worker). SAM builds the Lambda with its own
  Python 3.13 runtime image only if you use `--use-container`; otherwise it needs Python 3.13
  locally. If you only have an older Python, run `sam build --use-container` (needs Docker).

Check:
```
aws --version
sam --version
```

### 2.3 Log in with the deployer user
```
aws configure
```
Enter the deployer access key, its secret, region `us-east-1` (any region works; remember it),
output `json`. Verify: `aws sts get-caller-identity`.

### 2.4 Deploy
From the project folder:
```
sam build -t infra/template.yaml
sam deploy --guided
```
Answers to the prompts:
- Stack Name: `expense-tracker`
- AWS Region: the one you chose
- Parameter TelegramWebhookSecret: the secret from Part 1
- Parameter AllowedUserIds: your Telegram user id
- Parameter AlarmEmail: your email
- Parameter MonthlyBudgetUsd: `1`
- Confirm changes before deploy: `y`
- Allow SAM CLI IAM role creation: `y`
- Disable rollback: `n`
- "WebhookFunction Function Url has no authentication. Is this okay?": `y` (Telegram can't sign
  requests; the function itself checks your secret header)
- Save arguments to samconfig.toml: `y`
- SAM configuration file: press Enter (keeps `samconfig.toml`)
- SAM configuration environment: press Enter (`default`)
- "Deploy this changeset?": `y`

The webhook secret is hidden while you type or paste it, so the line looks empty. It is not
saved in `samconfig.toml`; SAM asks for it again on later deploys.

The secret prompt is hidden and easy to mistype. A more reliable way is to skip the guided prompts
and pass everything on the command line (the other answers are saved in `samconfig.toml`):
```
sam deploy --parameter-overrides "TelegramWebhookSecret=YOUR_SECRET AllowedUserIds=YOUR_ID AlarmEmail=you@example.com MonthlyBudgetUsd=1"
```

If the stack ends in ROLLBACK and a later `sam deploy` complains the stack can't be updated,
remove the failed stack first: `sam delete --stack-name expense-tracker`, then deploy again.

When it finishes, the **Outputs** list `WebhookUrl`, `QueueUrl` and `WorkerUserName`. Copy them.
(Show them again with `aws cloudformation describe-stacks --stack-name expense-tracker --query "Stacks[0].Outputs"`.)

### 2.5 Confirm the alarm email
AWS sends a "Subscription Confirmation" email from SNS and a budget notification setup email.
Click **Confirm subscription**. Without it you receive no alarms.

### 2.6 Create the worker's access key
In the console: **IAM → Users →** (the user named in `WorkerUserName`) **→ Security credentials →
Create access key → Application running outside AWS**. Save both values. This user can only
read and delete messages on this one queue.

### 2.7 Point Telegram at your Lambda
Linux/macOS:
```
export TELEGRAM_BOT_TOKEN=123456:ABC...
export WEBHOOK_SECRET=<your secret>
python scripts/set_webhook.py set <WebhookUrl>
python scripts/set_webhook.py info
```
Windows PowerShell:
```
$env:TELEGRAM_BOT_TOKEN="123456:ABC..."
$env:WEBHOOK_SECRET="<your secret>"
python scripts/set_webhook.py set <WebhookUrl>
python scripts/set_webhook.py info
```
`info` should show your URL and `pending_update_count` of 0. Now send your bot a photo:
it should answer "Received, processing…". The job waits in the queue until the worker runs.

If there's no answer, open CloudWatch → Log groups → `/aws/lambda/expense-tracker-WebhookFunction-...`.

---

## Part 3: Worker PC

### 3.1 Install Ollama and the model
1. Install Ollama from https://ollama.com/download (Windows, macOS, Linux).
2. Download a vision model. For under 6 GB of memory:
   ```
   ollama pull qwen2.5vl:3b     # ~3.2 GB download; the default
   ollama pull qwen3-vl:4b      # ~3.3 GB; newer, often better at text in images (needs Ollama 0.12.7+)
   ollama pull gemma3:4b        # ~3.3 GB; an alternative to compare
   ```
   Set the one you want as `OLLAMA_MODEL` in `.env`. Models of 7-8B (about 6 GB and up) don't fit
   a 6 GB budget. It also runs on CPU, much slower.
   By default extraction runs in two steps (the model first transcribes the receipt, then turns the
   text into JSON) and dates are parsed in code. Optionally set `OLLAMA_TEXT_MODEL=qwen2.5:3b`
   (`ollama pull qwen2.5:3b`) for a separate step-2 model. Ollama keeps one model in memory at a
   time, so peak memory is the larger of the two, not the sum.
3. Check: `ollama run qwen2.5vl:3b "hello"`, then type `/bye`.

### 3.2 Install the worker
Needs Python 3.11 or newer. Copy the project folder to the PC (unzip `expense-tracker.zip`), then:

**macOS** (the system Python is 3.9, too old, and its pip can fail on some Macs). Use Homebrew
Python and `uv`, which skips pip entirely:
```
brew install python@3.12 uv
cd expense-tracker
uv venv --python 3.12 .venv
. .venv/bin/activate
uv pip install -e ".[worker]"
```
Use `uv pip install ...` wherever this guide says `pip install ...`. Check `python --version` says 3.12.x.

**Linux:**
```
cd expense-tracker
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[worker]"
```
**Windows PowerShell:**
```
cd expense-tracker
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[worker]"
```
(If PowerShell blocks the activate script: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.)

### 3.3 Configure
Copy `.env.example` to `.env` and fill in:
```
TELEGRAM_BOT_TOKEN=<bot token>
QUEUE_URL=<QueueUrl output>
AWS_REGION=<your region>
AWS_ACCESS_KEY_ID=<worker user key>
AWS_SECRET_ACCESS_KEY=<worker user secret>
```
Leave the rest as is for now. Don't commit `.env` anywhere.

### 3.4 Test the model on a real receipt, before running the worker
```
expense-db try C:\path\to\receipt.jpg
```
It prints the JSON the model extracted and any warnings. Try 5 to 10 of your real receipts
and check merchant, date and total. If results are poor, try a bigger model or tell me what goes wrong.

### 3.5 Run it
```
expense-worker
```
It should log `polling https://sqs...` and then process the photo you sent earlier; the bot
replies with the summary. Stop with Ctrl+C (it finishes the current job first).

Check the data:
```
expense-db recent
expense-db month
```

### 3.6 Keep it running (and start it at login)
Two programs must be running: **Ollama** (the model server, started once and left on) and
**`expense-worker`**. You do not need a terminal window for either.

- **macOS, Ollama:** either the Ollama app (set to open at login) or the Homebrew service:
  `brew services start ollama` (starts now and at every login). No `ollama serve` needed.
- **macOS, worker:** use a LaunchAgent (cron is the wrong tool; the worker is a long-running
  process, and launchd restarts it if it crashes). Edit the three `/Users/YOURNAME/...` paths in
  `deploy/com.expensetracker.worker.plist`, then:
  ```
  cp deploy/com.expensetracker.worker.plist ~/Library/LaunchAgents/
  launchctl load ~/Library/LaunchAgents/com.expensetracker.worker.plist
  tail -f worker.log
  ```
  Stop it with `launchctl unload ~/Library/LaunchAgents/com.expensetracker.worker.plist`.
  **Prefer a shortcut?** Double-click `deploy/start-worker.command` (run `chmod +x` on it once). It
  opens Terminal and runs the worker; closing the window stops it. Add it under System Settings >
  General > Login Items to start it at login. The LaunchAgent above is better for unattended use
  (restarts on crash, no window).
  A LaunchAgent runs while you are logged in. For a headless Mac, enable automatic login in
  System Settings, or ask for a LaunchDaemon variant.
- **Linux:** edit paths/user in `deploy/expense-worker.service`, copy it to
  `/etc/systemd/system/`, then `sudo systemctl enable --now expense-worker`.
  Logs: `journalctl -u expense-worker -f`.
- **Windows:** Task Scheduler: create a task "At log on" that runs
  `C:\path\to\expense-tracker\.venv\Scripts\expense-worker.exe` with "Start in" set to the project
  folder (so it finds `.env`), and tick "Run whether user is logged on or not" and
  "If the task fails, restart every 1 minute". Ollama itself autostarts after installation.

If the worker starts before Ollama is ready, the job simply fails and SQS retries it 5 minutes
later (up to 3 tries), so a slow login does not lose receipts.

If the PC is off, nothing is lost: photos wait in the queue for up to 14 days, and you get an
email if one waits over 2 hours.

---

### Upgrading to the Edit button
Each summary message has an **Edit** button (fix merchant, total, date, category or payment method).
Button taps travel through the same queue, so after updating the code:
1. Redeploy the Lambda: `sam build -t infra/template.yaml` then `sam deploy`.
2. Register the webhook again so Telegram also sends button taps: `python scripts/set_webhook.py set <WebhookUrl>`.
3. Restart the worker. The new `pending_edits` table is created automatically.

---

### Commands
- `/mes` shows the expenses of the current month (by the purchase date stored on each expense), grouped by currency and category. `/mes 9`, `/mes septiembre` and `/mes sep 2025` show other months. A month name with no year means the most recent such month that is not in the future. "This month" uses `TIMEZONE` in `.env` (default `America/Lima`).
- `/gastos` sends one button per category that has expenses this month (with how many). Tapping one sends every expense of that category: date, merchant, total and payment method, plus the total per currency (⚠️ marks expenses still to review). The buttons stay, so you can open other categories from the same message. `/gastos octubre` (or `/gastos 10`, `/gastos oct 2025`) does the same for another month, reading the month like `/mes`. Expenses without a date are not listed.
- `/metodos` works like `/gastos` but groups by payment method: one button per method used that month, and each line of a list shows the expense's category instead. Expenses with no payment method get a "Sin método" button. `/metodos octubre` reads the month like `/mes`.
- `/cancelar` closes an open edit prompt.
- `/start` and `/help` are answered by the Lambda and need no worker.

Commands travel through the queue as their own message type, so after updating run `pip install -e ".[worker]"` (new `tzdata` dependency), `sam build -t infra/template.yaml`, `sam deploy`, and restart the worker. To list them in Telegram's command menu, send `/setcommands` to @BotFather once and answer with `mes - Resumen de gastos del mes`, `gastos - Gastos de una categoría`, `metodos - Gastos de un método de pago`, `pago - Registrar un pago en efectivo` and `cancelar - Cancelar la edición abierta`.

`/gastos` and `/metodos` need no database change: update the code, `sam build -t infra/template.yaml`, `sam deploy` (for the "Buscando categorías…" reply and the new `/help` text) and restart the worker.

`/pago 12.50 taxi` registers a cash payment without a photo (today's date, default currency, optional merchant); a bare `/pago` asks for the amount. Because `pending_edits.expense_id` is now nullable, drop that table once in each existing database so it is recreated: `DROP TABLE IF EXISTS pending_edits;`.

---

## Troubleshooting

| Symptom | Check |
|---|---|
| Bot never answers "Received…" | `set_webhook.py info` for `last_error_message`; Lambda logs in CloudWatch; the secret in AWS and in `set_webhook` must match; your user id must be the one in `AllowedUserIds` |
| Worker: `missing settings` | `.env` must be in the folder where you run the command |
| Worker: `AccessDenied` on SQS | You used the wrong keys: they must be the WorkerUser's, and the region must match |
| Worker: connection refused to localhost:11434 | Ollama isn't running (`ollama serve`) |
| macOS: `No such file .venv/bin/activate`, or the venv step fails with `ensurepip ... exit status 1` | The venv wasn't created. Don't use the system `python3` (3.9). Use the `brew install python@3.12 uv` steps in 3.2 |
| macOS: `ValueError: invalid literal for int()` from pip (`truststore/_macos.py`) | pip can't read the macOS version here. Use `uv` as in 3.2 instead of pip |
| `pip install -e` says `setup.py or setup.cfg not found` | pip is too old (pip 21). Use `uv`, or `python -m pip install --upgrade pip` first |
| `sam deploy` fails: `ParameterValue for TelegramWebhookSecret contains invalid characters` | The secret may only contain letters, digits, `_` and `-`. Pass it with `--parameter-overrides` (see 2.4) |
| `set_webhook.py` gets HTTP 400 | URL must be the full `https://...` WebhookUrl; secret must match the deploy and use only allowed characters. Use the current script: it prints Telegram's reason |
| Model very slow / out of memory | Use a smaller model, set `EXTRACTION_MODE=single`, and make sure no other model stays loaded (`ollama ps`) |
| Receipt flagged ⚠️ | Normal for blurry or odd receipts; the note says why |
| Unexpected AWS email about cost | Open Billing → Cost Explorer and see which service; this stack should cost $0 |

## Uninstall (not part of setup)

Only when you want to remove the project from AWS for good; the bot stops working and queued
receipts are lost. This removes the function, queues, worker IAM user, alarms and budget: `sam delete --stack-name expense-tracker`.
