# Email score changes with n8n

`score_change_alert.json` is an n8n workflow. When an account's score or tier changes,
signal-scorer posts the change to the workflow's webhook, and the workflow sends one email
with the old and new score, and which reasons were added or dropped.

```
signal-scorer  ->  Score changes webhook  ->  Who gets the email  ->  Write the email  ->  Send the email
```

## Setup

1. In n8n, create a workflow and choose **Import from File**. Pick `score_change_alert.json`.
2. Open **Score changes webhook** and create a Header Auth credential. Name:
   `X-Signal-Scorer-Token`. Value: a long password you make up.
3. Open **Who gets the email** and replace the two example addresses.
4. Open **Send the email** and add your SMTP credential.
5. Turn the workflow on (**Publish**), and copy the webhook's **Production URL**.
6. Add both to `.env`:

```
ALERT_WEBHOOK_URL=https://your-n8n/webhook/signal-scorer
ALERT_WEBHOOK_TOKEN=the password from step 2
```

`run`, `retry-failed` and `review approve/correct` now send an alert when a score changes.
Without `ALERT_WEBHOOK_URL`, nothing is sent.

```bash
uv run signal-scorer notify --dry-run   # changes not reported yet
uv run signal-scorer notify             # send them, e.g. after a failed alert
```

## How it behaves

- **The first score isn't a change.** It's remembered, and later scores are compared with it.
- **Failed alerts are retried.** The webhook answers only after the email step finishes. If
  that fails, signal-scorer keeps the change and sends it again next time.
- **Repeats are possible.** If the email goes out but the answer is lost, the same change
  is emailed again.
- **Provisional scores are marked.** A source was missing, so a drop may not be real.
- **Held-out test accounts are never sent.**

Tested end to end on n8n 2.50.23 with a local test mail server: a changed score, a repeat run,
a wrong password, and a mail server that was down and came back.
