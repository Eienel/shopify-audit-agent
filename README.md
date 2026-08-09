# Shopify Audit & Outreach Agent

An AI agent, built on the [Coasty](https://coasty.ai) computer-use API, that
**finds new small Shopify stores entirely on its own**, audits each one for
genuine, fixable problems, and drafts a **different email for every store**
built out of that store's own findings — behind a private dashboard, with a
human approval gate before anything is marked ready to send.

It remembers every store it has ever processed, so it never wastes a run
re-contacting the same lead.

## The problem

Freelance Shopify optimizers spend real time manually hunting leads, then
cold-pitch stores with the same generic message: *"Hi, want to hire me?"*
Slow, unscalable, and low response rate because nothing in it is specific.

This removes both bottlenecks. Every run finds NEW stores by itself, visits
each one, records **specific evidence-backed problems**, and writes an email
that names those exact problems — so it's obvious you actually looked at
*their* shop.

## What you see, per store

The dashboard never shows a generic summary. Each store gets its own card:

| | |
|---|---|
| **Opportunity score** | 1–10, colour-coded, with the agent's reason for it |
| **What we would solve for this store** | Every problem separately: what was *observed* (the page, the element, the measured number), what it *costs them*, and the *fix* |
| **Independent re-check** | The top finding retested by a second agent pass using a different method — confirmed, did not reproduce, or inconclusive |
| **Email proposed for this store** | The exact recipient, subject and body that would go out, drafted from that store's findings only |
| **Approve / Skip** | Your decision. Nothing is ever sent by this tool |

Two stores can't get the same message, because the message is generated from
their own problem list. The card tells you exactly what you'd be solving and
exactly what you'd be sending, before you commit to anything.

## How it works

Six phases, orchestrated by `shopify_audit_agent.py`:

0. **Discover** — an agent searches the web for real, small, active,
   independent Shopify stores, skipping everything in `seen_stores.json`. It
   must open each candidate and confirm it's a live Shopify storefront before
   returning it. **There is no fallback list of URLs.** If an attempt comes
   up short, the agent searches again with a different strategy (launch
   posts on social, maker directories, local listings, roundups) up to four
   times. If it still finds nothing, the run fails loudly rather than
   quietly recycling hardcoded leads.
1. **Audit** — an agent visits the live site (homepage, a product page, and
   the add-to-cart flow, never completing a purchase) and returns structured
   findings: speed, image weight, mobile layout, broken links, checkout
   friction, trust signals. Each problem carries its own evidence, impact
   and fix. Generic observations are explicitly rejected by the prompt.
2. **Verify** — a second, independent pass re-checks the single most severe
   finding using a *different* method, and is told to report honestly if it
   doesn't reproduce.
3. **Rank** — completed audits first, then by opportunity score, then by
   number of problems. A failed audit can never sit mid-table on a default
   score.
4. **Draft** — a per-store email, generated from only that store's findings,
   required to quote at least two concrete observations and forbidden from
   inventing results or case studies.
5. **Approve** — you approve or skip each store. Only approved messages
   reach the "ready to send" section of `audit_report.md`.

## The dashboard

The UI is a small **Flask** app (`app.py`) — pure Python, no npm, no build
step. It runs a local web server and you use it in a browser. Progress
streams in live while the agent works.

### It's private

The dashboard refuses to start without an access key, so it can never be
left open by accident.

- **Owner key** — yours, set as `APP_ACCESS_KEY`.
- **Issued keys** — for anyone else you grant or sell access to, managed by
  `access.py`. Each key has a label, optional expiry, and can be revoked.
  Keys are stored only as salted SHA-256 hashes; the plaintext is shown once
  at issue time. Verification is constant-time.

```bash
python3 access.py issue "customer@example.com" --days 30
python3 access.py list
python3 access.py revoke sk-audit-...
```

**Charging for access:** `access.py` is the entire integration surface. In a
Stripe/Paddle/Gumroad webhook for a completed checkout, call
`issue_key(label=customer_email, days=30)` and email the returned key to the
buyer. Expiry and revocation are already enforced on every request. Payment
processing itself is deliberately not implemented here.

## Setup

Requires Python 3.10+ and a Coasty API key.

```bash
pip install -r requirements.txt

export COASTY_API_KEY="sk-coasty-live-your-key-here"
export APP_ACCESS_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export APP_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

`APP_SECRET_KEY` is optional — without it a random one is generated and your
session ends on restart.

## Running it

**Dashboard:**

```bash
python3 app.py
# → http://127.0.0.1:5000, sign in with APP_ACCESS_KEY
```

**Terminal, same pipeline:**

```bash
python3 shopify_audit_agent.py        # uses DAILY_TARGET
python3 shopify_audit_agent.py 8      # find 8 stores
```

Both write `audit_report.md` (ranked findings, verification notes, per-store
emails, and an approved-and-ready-to-send section) and update
`seen_stores.json`.

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `COASTY_API_KEY` | — | Required. Your Coasty key |
| `APP_ACCESS_KEY` | — | Required for the dashboard. Your owner key |
| `APP_SECRET_KEY` | random | Flask session signing key |
| `DAILY_TARGET` | `5` | Stores to discover per run |
| `TASK_TIMEOUT_SECONDS` | `900` | Hard cap per agent task |
| `APP_HOST` / `APP_PORT` | `127.0.0.1` / `5000` | Where the dashboard listens |
| `APP_HTTPS_ONLY` | off | Set when serving over HTTPS, to mark cookies Secure |
| `SEEN_STORES_FILE` | `seen_stores.json` | Lead memory |
| `REPORT_FILE` | `audit_report.md` | Report output |

The dashboard binds to localhost by default. If you expose it beyond your own
machine, put it behind HTTPS (a reverse proxy or tunnel), set
`APP_HTTPS_ONLY=1`, and run it under a real WSGI server rather than Flask's
development server.

## Reliability

Every agent call is bounded and recoverable:

- polling stops at `TASK_TIMEOUT_SECONDS` instead of looping forever
- network and 5xx failures retry with exponential backoff; 4xx surfaces
  immediately with the real status code instead of being retried
- idempotency keys are stable per step, so a retry resumes the same run
  rather than starting (and billing) a second one
- if an agent answers in prose instead of JSON, URLs, scores and emails are
  salvaged from the text
- if the drafting agent fails, the email is composed from that store's own
  recorded findings — still store-specific, never a generic template
- a store whose audit didn't complete is marked failed and ranked last,
  instead of quietly scoring a default 5

## Files

| File | Purpose |
|---|---|
| `shopify_audit_agent.py` | Pipeline engine + CLI |
| `app.py` | Flask dashboard and JSON API |
| `access.py` | Access keys: issue, verify, expire, revoke |
| `templates/` | Dashboard and sign-in pages |

`seen_stores.json`, `access_keys.json` and `audit_report.md` are generated at
runtime and gitignored — access keys and lead lists should never be committed.

## Safety

- The audit prompt forbids inventing problems, metrics or contact details.
- Emails are drafted only. **Nothing in this project sends email.** Approving
  a message moves it into the report's ready-to-send list; sending is a
  deliberate human act.
- Contact emails are only ever those the store publishes on its own site.

## License

MIT — free to use, adapt, and build on.
