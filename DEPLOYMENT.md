# Deploying Mello Outbound

Getting off "laptop + ngrok" and onto something that can run a 7-day client trial unattended.

## The shape of it

Two services, deliberately separate — they have opposite requirements.

| Service | Image | Plan | Why |
|---|---|---|---|
| **REST API / dashboard backend** | `backend/Dockerfile` | free tier is fine | Small, stateless, no ML deps. Spin-down is harmless. |
| **Voice agent** | `backend/Dockerfile.voice` | **must be always-on (paid)** | Holds a WebSocket per live call, loads Silero/torch, keeps itself warm. |

Both run `app.main:app` — same code, different dependency sets. Only the voice service needs to be
reachable by Twilio.

> **Never deploy the voice service to Vercel.** It needs persistent WebSockets. Render, Railway,
> Fly, or any plain VPS are all fine.

## The three things that will bite you

### 1. SQLite is ephemeral in a container — you WILL lose the trial data

`demo.db` lives on the container filesystem. Every redeploy or restart wipes it: the imported
contacts, every call attempt, the report history. That's unrecoverable and it happens silently.

**Fix before the trial, not during it:** set `DATABASE_URL` to a Postgres/Supabase URI. The code
already handles this — `postgres://` and `postgresql://` are rewritten to the installed psycopg
driver, and the connection pool is configured for Supabase's pooler (pre-ping + recycle). It is a
config change, not a code change.

```
DATABASE_URL=postgresql://user:pass@host:5432/dbname
```

Leave it blank only for local development.

### 2. A spin-down plan kills the first call of every session

The voice pipeline takes ~17s to cold-start (Silero VAD + the Sarvam STT websocket + first TTS).
`_keep_pipeline_warm` in `app/main.py` pre-warms at boot and every 4 minutes — but a free instance
that sleeps discards that entirely, so the first caller gets a long silence and hangs up.

Use an always-on instance for the voice service. Warmth also decays after ~10 idle minutes, so warm
it deliberately right before a demo.

### 3. `PUBLIC_BASE_URL` is what replaces ngrok

Twilio builds two callbacks from it — the TwiML URL that bridges the call to the bot, and the status
callback that reports no-answer/busy/failed. If it still points at an ngrok domain after deploy,
calls connect to nothing.

```
PUBLIC_BASE_URL=https://mello-voice.onrender.com    # no trailing slash
```

## Environment variables

| Variable | Needed by | Notes |
|---|---|---|
| `DATABASE_URL` | both | Postgres for anything real (see above) |
| `PUBLIC_BASE_URL` | voice | The deployed HTTPS origin — Twilio calls back to it |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` / `TWILIO_FROM_NUMBER` | voice | Carrier credentials |
| `CEREBRAS_API_KEY` | voice | LLM (paid key — the free tier stalls) |
| `SARVAM_API_KEY` | voice | STT + TTS |
| `SARVAM_STT_LANGUAGE` | voice | `hi-IN`. **Not** `en-IN` — that mangles Hindi speech |
| `OUTBOUND_DLT_REGISTERED` | voice | **The master arm switch.** See below |
| `OUTBOUND_TEST_NUMBERS` | voice | Allowlist for `/test-call` (trial accounts can only dial verified numbers) |
| `WHATSAPP_*` | voice | Optional; delivery is blocked until a production sender exists |
| `API_KEY` | api | Protects the dashboard API |
| `CORS_ORIGINS` | api | The dashboard origin |

## Arming the dialer

`OUTBOUND_DLT_REGISTERED` defaults to **false**, and while it is false the compliance gate refuses
every single dial — whatever the scheduler does. That is intentional: a misconfigured cron cannot
call a thousand people by accident.

Set it to `true` only once the calling registration (TRAI/TCCCPR — DLT headers, sender registration)
is genuinely in place. It is a compliance assertion, not a feature flag.

Verify it is still disarmed:

```bash
curl -X POST https://<voice-host>/clients/1/campaigns/1/tick
```

`{"placed": 0, "reason": "dlt_unregistered"}` means the safety is on.

## Running a campaign

1. **Import the leads** (dry run first — it writes nothing and reports exactly what it would do):

```bash
curl -X POST "https://<host>/clients/1/campaigns/1/contacts/import?dry_run=true" -F "file=@leads.xlsx"
```

2. **Configure the schedule** on the campaign's `script_params`:

```json
{ "calling_days": ["mon", "tue", "wed", "thu"], "daily_call_cap": 50 }
```

plus `window_start` / `window_end` (e.g. 18:00-21:00) and `concurrency` on the campaign row.
Calls outside those days/hours are refused by the compliance gate, not merely skipped by the runner.

3. **Drive it with a scheduler.** One HTTP call, on a timer (cron, Render Cron Job, a systemd timer):

```bash
curl -X POST https://<voice-host>/clients/1/campaigns/1/tick
```

Every tick reclaims stranded calls and tops the campaign up to `concurrency`. It is safe to run
around the clock — outside the calling window it simply places nothing and tells you why.

4. **Send the daily report:**

```bash
curl "https://<host>/clients/1/campaigns/1/report.csv?date=2026-08-22" -o interested.csv
```

## Hot-lead routing

Configure on the campaign's `script_params`. Both mechanisms are supported, so switching is config,
not a rewrite:

```json
{
  "transfer": {
    "mode": "transfer",
    "primary": "8655056512",
    "fallback": "9653679703",
    "hours_start": "18:00",
    "hours_end": "21:00"
  }
}
```

| mode | Behaviour |
|---|---|
| `transfer` | Bridge the live call: ring `primary`, then `fallback`, and if neither answers hand the caller **back to the agent** to book an appointment |
| `notify` | Finish the call ourselves and alert immediately — no live bridge |
| `off` | Neither; the daily report is the only handoff (default) |

Outside `hours_start`–`hours_end` a transfer is automatically downgraded to a notification, because
ringing an unattended phone in front of an interested customer is worse than not trying.

## Watching for silent failure

A trial runs unattended in the evening. These are the failures that produce nothing while looking
fine, so they are alerted on: the carrier rejecting calls, nobody answering at all (a flagged caller
ID), a stall during calling hours, and the budget running out.

```bash
curl "https://<host>/clients/1/alerts?notify=true"
```

Set `ALERT_WEBHOOK_URL` to a Slack/Teams incoming webhook to have them delivered; without it they
are logged only. Poll it on a timer alongside the tick. Alerting never raises into the call path —
a missed notification is bad, a crashed dialer is worse.

## Retention and deletion

The client asked for a deletion timeline and written confirmation. Both are endpoints, and both
default to a dry run because deletion is irreversible.

```bash
# Routine: drop call data past its retention window
curl -X POST "https://<host>/clients/1/retention/purge?retention_days=30&dry_run=false"

# End of trial, client did not proceed — returns written confirmation text
curl -X POST "https://<host>/clients/1/data-deletion" \
  -H "Content-Type: application/json" \
  -d '{"confirm_client_id": 1, "dry_run": false}'
```

> **The do-not-call list is deliberately retained through deletion.** Wiping it would mean calling
> the exact people who asked us to stop on the next import. The confirmation text says so — it is a
> point to explain to the client, not an omission to hide.

## Pre-flight checklist

- [ ] `DATABASE_URL` points at Postgres (not SQLite)
- [ ] Voice service is on an always-on plan
- [ ] `PUBLIC_BASE_URL` is the deployed URL, not ngrok
- [ ] `/health` returns OK on both services
- [ ] A test call connects end to end and its outcome lands on the dashboard
- [ ] `tick` reports `dlt_unregistered` until you deliberately arm it
- [ ] Calling window, calling days, daily cap and concurrency are set per the client's agreement
- [ ] The client's do-not-call list is loaded via `POST /clients/{id}/opt-outs` **before** the first tick
- [ ] Someone is on call during trial hours for live escalations
