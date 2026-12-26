# Bounty Radar 机会雷达

A personal agent that runs on a [Fly.io Sprite](https://fly.io) and uses the
Sprites **GitHub connector** to hunt for bounty / hackathon opportunities for
its owner, score them, and keep an eye on every contest deadline.

Built for the Fly.io **Hack-mas** hackathon (Dec 26, 2026 – Jan 1, 2027).

**Live demo:** https://hackmas-agent-cal6n.sprites.app

## What it does

- **Opportunity radar** — searches GitHub for open issues labelled `bounty`
  and hackathon/prize issues, then scores each one (0–100) by money clues in
  the text, deadline proximity, skill match (AI agents, Python, automation…),
  competition level, and recent activity. Every score shows its reasons.
- **Deadline board** — countdown cards for the owner's current contests
  (Fly.io Hack-mas, Cloud9 × JetBrains, VisionPsy, Twilio Voice AI,
  DeveloperWeek 2027).
- **Owner panel** — the owner's GitHub profile and most recently updated
  repositories, read through the connector.
- **Daily automation** — a Sprites automation (cron) runs the agent every
  morning to refresh the data and write a daily report; when the report
  repository exists, the report is also posted as a GitHub issue.
- **JSON API** — `GET /api/data` returns everything the page shows;
  `GET /healthz` is a liveness check.

## Architecture

```
┌──────────────────────────── Fly.io Sprite ────────────────────────────┐
│  app.py (Python stdlib only, HTTP on :8080, registered as `http` svc) │
│      │                                                                │
│      │ 1. sprite-env connectors find github  (JSON by default)       │
│      │    → connector.gateway_base_url                                │
│      │ 2. GET <gateway>/user, /user/repos, /search/issues?q=...       │
│      ▼    (no Authorization header, no token in the Sprite)           │
│  sprite.internal connector gateway ── attaches stored credential ──▶  │
└───────────────────────────────────────────────────────────────────────┘
                                                        api.github.com
```

- **No credential in the Sprite.** The GitHub OAuth credential lives in the
  Sprites connector. The agent discovers the gateway base URL at runtime via
  `sprite-env connectors find github` (JSON by default inside a Sprite) and calls
  `http://sprite.internal/v1/gateway/github/<connection_id>/<github_api_path>`
  with **no** `Authorization` header — the gateway identifies the calling
  Sprite, checks the connector access policy, and attaches the credential.
- **Honest fallback.** If the gateway is unreachable, the agent falls back to
  the public, unauthenticated GitHub API and labels the data source on the
  page. If that fails too, it shows "unavailable" — it never fabricates data.
- **Zero dependencies.** Pure Python 3 standard library (`http.server`,
  `urllib`, `json`, …), so it runs anywhere Python does.
- **Spend guard.** The Sprite has a $1/month spend limit set with
  `fly sprites spend-limit set hackmas-agent 1`.

## How it was deployed

```bash
# create the Sprite (org: liming-691) and authorize the GitHub connector
# for it in the Fly dashboard (Connectors → GitHub → allow this Sprite)
fly sprites create -o liming-691 hackmas-agent

# ship the code into the Sprite (stream it in as the sprite user so the
# service can read it; `file push` lands files root-owned)
fly sprites exec -o liming-691 -s hackmas-agent -- mkdir -p /home/sprite/bounty-radar/data
fly sprites exec -o liming-691 -s hackmas-agent --stdin -- \
  sh -c 'cat > /home/sprite/bounty-radar/app.py' < app.py

# register + start the HTTP service on port 8080
fly sprites services register -o liming-691 -s hackmas-agent http \
  --port 8080 --cwd /home/sprite/bounty-radar -- python3 app.py

# make the demo URL public
fly sprites config update -o liming-691 hackmas-agent --url-auth public

# daily report automation, 07:00 Asia/Shanghai
fly sprites automations create -o liming-691 -s hackmas-agent daily-report \
  --cron '0 7 * * *' --timezone Asia/Shanghai --exec --timeout 10m \
  -- sh -c 'cd /home/sprite/bounty-radar && python3 app.py --daily'

# cap spending
fly sprites spend-limit set -o liming-691 hackmas-agent 1
```

## Run locally

```bash
python3 app.py            # serves http://localhost:8080
python3 app.py --daily    # fetch data, write data/report-<date>.md
```

Outside a Sprite there is no connector gateway, so local runs use the public
unauthenticated GitHub API fallback (labelled as such on the page). Set
`BOUNTY_GATEWAY_BASE` to point at a gateway explicitly.

## Demo notes

- Open the live URL: the radar header, deadline countdowns, and scored
  opportunity cards are rendered from live GitHub data fetched through the
  connector gateway; the badge under the title states the exact data source
  and fetch time.
- `/api/data` shows the same data as JSON, including the gateway base URL
  actually used (the connection ID is not a secret; the credential never
  leaves the connector).
