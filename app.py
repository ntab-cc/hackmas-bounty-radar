#!/usr/bin/env python3
"""Bounty Radar 机会雷达 — a personal agent on Fly.io Sprites.

Watches GitHub for bounty / hackathon opportunities for its owner and tracks
the owner's contest deadlines. Pure Python standard library, no dependencies.

GitHub access goes through the Sprites GitHub connector gateway: the
credential lives in the connector, never in this Sprite. The gateway base URL
is discovered at runtime via `sprite-env connectors find github`.
If the gateway is unavailable the agent falls back to the public,
unauthenticated GitHub API and labels the data source on the page.
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OWNER = "ntab-cc"
REPORT_REPO = "hackmas-bounty-radar"
# Last-resort fallback only; the real gateway URL is discovered dynamically.
FALLBACK_GATEWAY = "http://sprite.internal/v1/gateway/github/RCIxHbf6EG0oDjsLvI-YBw"
PUBLIC_API = "https://api.github.com"
CACHE_TTL = 600  # seconds
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

# The owner's current contests (deadline, timezone note, prize note).
CONTESTS = [
    {"name": "Fly.io Hack-mas", "deadline": "2027-01-01T23:59:00-08:00",
     "note": "Pacific Time · Grand prize $2,500"},
    {"name": "Cloud9 x JetBrains Hackathon", "deadline": "2027-01-13T03:00:00+08:00",
     "note": "Asia/Shanghai · $25,000 prize pool"},
    {"name": "VisionPsy Hackathon (DoraHacks)", "deadline": "2027-01-18T00:00:00+08:00",
     "note": "Asia/Shanghai · 2,750 USDT prize pool"},
    {"name": "Twilio Voice AI Hackathon (Devpost)", "deadline": "2027-01-26T09:00:00+08:00",
     "note": "Asia/Shanghai · $30,000 prize pool"},
    {"name": "DeveloperWeek 2027 Hackathon", "deadline": "2027-02-12T02:00:00+08:00",
     "note": "Asia/Shanghai"},
]

SKILL_KEYWORDS = ["python", "ai", "agent", "llm", "javascript", "typescript",
                  "automation", "bot", "api", "web", "machine learning"]
MONEY_RE = re.compile(
    r"(?:\$|USD|USDT|USDC)\s?([\d,]+(?:\.\d+)?)\s?([kK])?|([\d,]+(?:\.\d+)?)\s?([kK])?\s?(?:USD|USDT|USDC|dollars)",
    re.IGNORECASE
)
DATE_RE = re.compile(r"(202[6-9])[-/](0?[1-9]|1[0-2])[-/](0?[1-9]|[12]\d|3[01])")
MONTHS = {
    'jan': 1, 'january': 1, 'feb': 2, 'february': 2, 'mar': 3, 'march': 3,
    'apr': 4, 'april': 4, 'may': 5, 'jun': 6, 'june': 6,
    'jul': 7, 'july': 7, 'aug': 8, 'august': 8, 'sep': 9, 'september': 9,
    'oct': 10, 'october': 10, 'nov': 11, 'november': 11, 'dec': 12, 'december': 12
}
MONTH_DATE_RE = re.compile(
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(?:\d{1,2}\s*[\u2013\u2014-]\s*)?(\d{1,2})(?:st|nd|rd|th)?,?\s+(202[6-9])",
    re.IGNORECASE
)
DEADLINE_KEYWORD_RE = re.compile(
    r"(?:deadline|due|ends?|until|closes?|by)\s*[:\-]?\s*(?:[a-z]+\s+)?((?:202[6-9][-/]\d{1,2}[-/]\d{1,2})|(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(?:\d{1,2}\s*[\u2013\u2014-]\s*)?\d{1,2}(?:st|nd|rd|th)?,?\s+202[6-9]))",
    re.IGNORECASE
)

_cache = {"at": 0.0, "data": None}
_lock = threading.Lock()


# ---------------------------------------------------------------- gateway --

def discover_gateway():
    """Ask sprite-env for the GitHub connector gateway URL for this Sprite."""
    env_override = os.environ.get("BOUNTY_GATEWAY_BASE")
    if env_override:
        return env_override.rstrip("/")
    exe = shutil.which("sprite-env") or "/.sprite/bin/sprite-env"
    try:
        # Inside a Sprite this prints JSON by default (no --json flag).
        out = subprocess.run([exe, "connectors", "find", "github"],
                             capture_output=True, text=True, timeout=20)
        info = json.loads(out.stdout)
        if info.get("match") == "connected":
            url = (info.get("connector") or {}).get("gateway_base_url")
            if url:
                return url.rstrip("/")
    except Exception:
        pass
    return None


def gh_get(base, path, timeout=25):
    req = urllib.request.Request(base + path, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "bounty-radar-sprite-agent",
        # No Authorization header: the connector gateway attaches the
        # credential; the public API fallback is unauthenticated.
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def gh_post(base, path, payload, timeout=25):
    req = urllib.request.Request(base + path, method="POST",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={
                                     "Accept": "application/vnd.github+json",
                                     "Content-Type": "application/json",
                                     "User-Agent": "bounty-radar-sprite-agent",
                                 })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------- scoring --

def _parse_date_match(match_str):
    m = DATE_RE.search(match_str)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            pass
    m2 = MONTH_DATE_RE.search(match_str)
    if m2:
        month_str = m2.group(1).lower()
        if month_str in MONTHS:
            try:
                return datetime(int(m2.group(3)), MONTHS[month_str], int(m2.group(2)), tzinfo=timezone.utc)
            except ValueError:
                pass
    return None


def _extract_money(text):
    best = 0.0
    for m in MONEY_RE.finditer(text or ""):
        raw = m.group(1) or m.group(3) or "0"
        multiplier = m.group(2) or m.group(4)
        try:
            val = float(raw.replace(",", ""))
        except ValueError:
            continue
        if multiplier and multiplier.lower() == 'k':
            val *= 1000
        best = max(best, val)
    return best


def money_amount(title, body=""):
    title_amt = _extract_money(title)
    if title_amt > 0:
        return title_amt
    return _extract_money(body)


def parse_deadline(text):
    if not text:
        return None
    now = datetime.now(timezone.utc)

    km = DEADLINE_KEYWORD_RE.search(text)
    if km:
        dt = _parse_date_match(km.group(1))
        if dt and dt >= now:
            return dt

    candidates = []
    for m in DATE_RE.finditer(text):
        dt = _parse_date_match(m.group(0))
        if dt and dt >= now:
            candidates.append(dt)
    for m in MONTH_DATE_RE.finditer(text):
        dt = _parse_date_match(m.group(0))
        if dt and dt >= now:
            candidates.append(dt)

    if not candidates:
        return None
    return max(candidates)


def score_issue(issue):
    title = issue.get("title") or ""
    body = (issue.get("body") or "")[:4000]
    text = (title + "\n" + body).lower()
    labels = [ (l.get("name") or "").lower() for l in issue.get("labels") or [] ]
    score, reasons = 0, []

    if any("bounty" in l for l in labels):
        score += 30; reasons.append("bounty label +30")
    if any("hackathon" in l for l in labels) or "hackathon" in text:
        score += 12; reasons.append("hackathon +12")
    if any(w in text for w in ("prize", "reward", "paid", "奖金", "悬赏")):
        score += 8; reasons.append("prize/reward wording +8")

    amount = money_amount(title, body)
    if amount:
        pts = 25 if amount >= 1000 else 18 if amount >= 200 else 12 if amount >= 50 else 6
        score += pts; reasons.append(f"money clue ~${amount:,.0f} +{pts}")

    deadline = parse_deadline(title + "\n" + body)
    if deadline:
        days = (deadline.date() - datetime.now(timezone.utc).date()).days
        if days >= 0:
            if days <= 3:
                score += 4; reasons.append(f"deadline in {days}d (urgent) +4")
            elif days <= 30:
                score += 12; reasons.append(f"deadline in {days}d +12")
            elif days <= 90:
                score += 7; reasons.append(f"deadline in {days}d +7")

    hits = [k for k in SKILL_KEYWORDS if k in text]
    if hits:
        pts = min(15, 5 * len(hits))
        score += pts; reasons.append(f"skill match ({', '.join(hits[:3])}) +{pts}")

    comments = issue.get("comments") or 0
    if comments <= 2:
        score += 8; reasons.append("low competition +8")
    elif comments <= 10:
        score += 4; reasons.append("moderate competition +4")

    updated = issue.get("updated_at") or ""
    try:
        upd = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        age_days = (datetime.now(timezone.utc) - upd).days
        if age_days <= 7:
            score += 6; reasons.append("recently active +6")
    except ValueError:
        pass

    repo = ""
    m = re.search(r"github\.com/([^/]+/[^/]+)/", issue.get("html_url") or "")
    if m:
        repo = m.group(1)
    return {
        "title": title,
        "url": issue.get("html_url"),
        "repo": repo,
        "labels": [l.get("name") for l in issue.get("labels") or []][:5],
        "comments": comments,
        "updated_at": updated,
        "amount": amount or None,
        "deadline": deadline.date().isoformat() if deadline else None,
        "score": min(score, 100),
        "reasons": reasons,
    }


# ------------------------------------------------------------------ fetch --

def fetch_data():
    gateway = discover_gateway()
    attempts = []
    if gateway:
        attempts.append(("Sprites GitHub connector gateway", gateway))
    elif Path("/.sprite/bin/sprite-env").exists():
        # Inside a Sprite but discovery failed: try the known gateway URL.
        attempts.append(("Sprites GitHub connector gateway (fallback URL)", FALLBACK_GATEWAY))
    attempts.append(("Public GitHub API (unauthenticated fallback)", PUBLIC_API))

    errors = []
    for source, base in attempts:
        try:
            user = gh_get(base, "/user" if base != PUBLIC_API else f"/users/{OWNER}")
            repos = gh_get(base, "/user/repos?sort=updated&per_page=6"
                           if base != PUBLIC_API
                           else f"/users/{OWNER}/repos?sort=updated&per_page=6")
            queries = [
                "is:issue is:open label:bounty",
                "is:issue is:open hackathon prize in:title,body",
            ]
            seen, issues = set(), []
            for q in queries:
                path = "/search/issues?q=" + urllib.parse.quote(q) + "&sort=updated&per_page=20"
                result = gh_get(base, path)
                for item in result.get("items", []):
                    if item.get("id") not in seen and "pull_request" not in item:
                        seen.add(item.get("id"))
                        issues.append(item)
            opportunities = sorted((score_issue(i) for i in issues),
                                   key=lambda o: -o["score"])[:12]
            return {
                "source": source,
                "gateway_base_url": base if base != PUBLIC_API else None,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "owner": {
                    "login": user.get("login"),
                    "avatar_url": user.get("avatar_url"),
                    "public_repos": user.get("public_repos"),
                    "followers": user.get("followers"),
                    "html_url": user.get("html_url"),
                },
                "repos": [{"name": r.get("full_name"), "url": r.get("html_url"),
                           "updated_at": r.get("updated_at"),
                           "language": r.get("language")} for r in repos],
                "opportunities": opportunities,
                "errors": errors,
            }
        except Exception as exc:  # try the next source; never fabricate data
            errors.append(f"{source}: {type(exc).__name__}: {exc}")
    return {"source": "unavailable", "fetched_at": datetime.now(timezone.utc).isoformat(),
            "owner": {}, "repos": [], "opportunities": [], "errors": errors}


def get_data(force=False):
    with _lock:
        if not force and _cache["data"] and time.time() - _cache["at"] < CACHE_TTL:
            return _cache["data"]
        data = fetch_data()
        _cache.update(at=time.time(), data=data)
        return data


def contests_with_countdown():
    now = datetime.now(timezone.utc)
    out = []
    for c in CONTESTS:
        dt = datetime.fromisoformat(c["deadline"])
        delta = dt - now
        out.append({**c, "days_left": delta.days,
                    "hours_left": int(delta.total_seconds() // 3600),
                    "passed": delta.total_seconds() < 0})
    return sorted(out, key=lambda c: c["deadline"])


# -------------------------------------------------------------------- UI --

def render_page(data):
    esc = html.escape
    owner = data.get("owner") or {}
    contests = contests_with_countdown()
    opps = data.get("opportunities") or []
    source = data.get("source", "unavailable")
    via_gateway = "gateway" in source

    def contest_card(c):
        if c["passed"]:
            left = "已截止 · closed"
        elif c["days_left"] >= 1:
            left = f"{c['days_left']} 天 · {c['days_left']}d left"
        else:
            left = f"{c['hours_left']} 小时 · {c['hours_left']}h left"
        date = c["deadline"][:10]
        return (f'<div class="contest"><div class="cname">{esc(c["name"])}</div>'
                f'<div class="cleft">{esc(left)}</div>'
                f'<div class="cnote">截止 {date} · {esc(c["note"])}</div></div>')

    def opp_card(o):
        labels = "".join(f'<span class="tag">{esc(str(l))}</span>' for l in o["labels"])
        reasons = " · ".join(esc(r) for r in o["reasons"]) or "—"
        amount = f' · ~${o["amount"]:,.0f}' if o.get("amount") else ""
        deadline = f' · deadline {o["deadline"]}' if o.get("deadline") else ""
        return (f'<div class="card"><div class="score">{o["score"]}</div><div>'
                f'<a href="{esc(o["url"] or "#")}" target="_blank" rel="noopener">{esc(o["title"])}</a>'
                f'<div class="meta">{esc(o["repo"])}{amount}{deadline} · 💬 {o["comments"]}</div>'
                f'<div>{labels}</div><div class="reasons">{reasons}</div></div></div>')

    repos = "".join(
        f'<li><a href="{esc(r["url"] or "#")}" target="_blank" rel="noopener">{esc(r["name"] or "")}</a>'
        f' <span class="meta">{esc(r["language"] or "")}</span></li>' for r in data.get("repos") or [])
    errors = "".join(f"<li>{esc(e)}</li>" for e in data.get("errors") or [])
    opp_html = "".join(opp_card(o) for o in opps) or \
        '<p class="meta">暂无机会数据（数据源不可用时不展示伪造数据）。No opportunity data right now.</p>'

    return f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bounty Radar 机会雷达</title>
<style>
 body{{margin:0;background:#050b14;color:#d7e6f5;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}}
 .wrap{{max-width:980px;margin:0 auto;padding:28px 18px 60px}}
 .radar{{width:110px;height:110px;border-radius:50%;margin:0 auto 14px;position:relative;
  background:radial-gradient(circle,#0b2a1e 0 18%,transparent 19%),repeating-radial-gradient(circle,#123 0 1px,transparent 1px 22px),#071423;
  border:2px solid #1f6f4a;overflow:hidden}}
 .radar::before{{content:"";position:absolute;inset:0;border-radius:50%;
  background:conic-gradient(from 0deg,rgba(52,255,170,.55),transparent 70deg);animation:sweep 4s linear infinite}}
 .radar::after{{content:"";position:absolute;width:8px;height:8px;border-radius:50%;background:#34ffaa;left:68%;top:30%;box-shadow:0 0 12px #34ffaa}}
 @keyframes sweep{{to{{transform:rotate(360deg)}}}}
 h1{{text-align:center;margin:6px 0 2px;font-size:34px;letter-spacing:1px}}
 .sub{{text-align:center;color:#8fb3cc;margin-bottom:8px}}
 .badge{{display:block;width:fit-content;margin:10px auto;padding:6px 14px;border-radius:999px;
  border:1px solid {"#1f6f4a" if via_gateway else "#8a6d1f"};color:{"#34ffaa" if via_gateway else "#ffd34d"};font-size:13px}}
 h2{{margin:34px 0 12px;font-size:20px;color:#9fd8ff}}
 .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}}
 .contest,.card{{background:#0a1626;border:1px solid #16324f;border-radius:14px;padding:14px 16px}}
 .cname{{font-weight:700}} .cleft{{font-size:26px;color:#34ffaa;margin:6px 0 2px}}
 .cnote,.meta{{color:#8fb3cc;font-size:13px}}
 .card{{display:flex;gap:14px;margin-bottom:12px;align-items:flex-start}}
 .score{{font-size:30px;font-weight:800;color:#34ffaa;min-width:52px;text-align:center;
  border:1px solid #1f6f4a;border-radius:12px;padding:8px 0;background:#071a12}}
 a{{color:#cfe9ff;text-decoration:none}} a:hover{{text-decoration:underline}}
 .tag{{display:inline-block;background:#12314d;color:#9fd8ff;border-radius:999px;
  padding:2px 9px;font-size:12px;margin:6px 4px 0 0}}
 .reasons{{color:#7fa6c4;font-size:12.5px;margin-top:8px}}
 ul{{line-height:1.9}} footer{{text-align:center;color:#5f7f9c;margin-top:44px;font-size:13px}}
 .err{{color:#ff9d9d;font-size:13px}}
</style></head><body><div class="wrap">
 <div class="radar"></div>
 <h1>🛰️ Bounty Radar 机会雷达</h1>
 <p class="sub">Personal agent for @{esc(owner.get("login") or OWNER)} — hunting GitHub bounties &amp; hackathons, watching every deadline.<br>
 为主人盯 GitHub 赏金与黑客松机会、管理参赛截止日的个人智能体。</p>
 <span class="badge">数据来源 Data source: {esc(source)} · fetched {esc((data.get("fetched_at") or "")[:19])} UTC</span>

 <h2>⏰ 参赛截止日看板 · Contest deadlines</h2>
 <div class="grid">{''.join(contest_card(c) for c in contests)}</div>

 <h2>🎯 机会雷达 · Top opportunities (scored)</h2>
 {opp_html}

 <h2>👤 主人仓库 · Owner's recent repos</h2>
 <ul>{repos or '<li class="meta">unavailable</li>'}</ul>
 {f'<ul class="err">{errors}</ul>' if errors else ''}
 <footer>Built on Fly.io Sprites + GitHub connector · credential stays in the connector, never in the Sprite<br>
 JSON API: <a href="/api/data">/api/data</a></footer>
</div></body></html>"""


# ----------------------------------------------------------------- daily --

def daily_report():
    data = get_data(force=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()
    lines = [f"# Bounty Radar daily report — {today}", "",
             f"Data source: {data['source']} · fetched {data['fetched_at']}", "",
             "## Contest deadlines"]
    for c in contests_with_countdown():
        lines.append(f"- {c['name']}: {c['deadline'][:10]} ({c['days_left']}d left) — {c['note']}")
    lines += ["", "## Top opportunities"]
    for o in data.get("opportunities") or []:
        lines.append(f"- [{o['score']}] [{o['title']}]({o['url']}) — {o['repo']}"
                     + (f", ~${o['amount']:,.0f}" if o.get("amount") else "")
                     + f" ({'; '.join(o['reasons'])})")
    if not data.get("opportunities"):
        lines.append("- (none fetched; source unavailable, no data fabricated)")
    report = "\n".join(lines) + "\n"
    (DATA_DIR / f"report-{today}.md").write_text(report, encoding="utf-8")
    (DATA_DIR / "latest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print(f"wrote {DATA_DIR / f'report-{today}.md'}")

    gateway = data.get("gateway_base_url")
    if gateway:
        try:
            gh_get(gateway, f"/repos/{OWNER}/{REPORT_REPO}")
        except Exception:
            print(f"repo {OWNER}/{REPORT_REPO} not found; report kept as file only")
            return
        issue = gh_post(gateway, f"/repos/{OWNER}/{REPORT_REPO}/issues",
                        {"title": f"Bounty Radar daily report — {today}", "body": report})
        print(f"posted daily report issue: {issue.get('html_url')}")
    else:
        print("gateway unavailable; report kept as file only")


# ---------------------------------------------------------------- server --

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body, ctype = b"ok", "text/plain"
        elif self.path.startswith("/api/data"):
            payload = dict(get_data())
            payload["contests"] = contests_with_countdown()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif self.path in ("/", "/index.html"):
            body = render_page(get_data()).encode("utf-8")
            ctype = "text/html; charset=utf-8"
        else:
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


if __name__ == "__main__":
    if "--daily" in sys.argv:
        daily_report()
    else:
        port = int(os.environ.get("PORT", "8080"))
        print(f"Bounty Radar listening on :{port}", flush=True)
        ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
