---
name: dealflow-check
description: >
  Checks a messy deal list (pasted from WhatsApp, email, Slack, etc.) against
  your Affinity CRM pipeline list and decides — per candidate — whether it's
  already on the pipeline (✓) or should be added as new (✗). Handles BOTH
  companies (by name/domain) and founders (by LinkedIn URL / name), looking
  them up in /organizations and /persons respectively. For founders, a match
  qualifies as "on the pipeline" if any of their associated companies is.
  Auto-commits the decision; never prompts to pick between alternatives.
  Handles varied input formats — bulleted lists, numbered lists, prose,
  CSV-ish rows, with or without domains, emojis, etc. Produces a terminal
  table and (optional) styled HTML email summary. Usage: /dealflow-check
  <paste the list on the same or following lines>
---

Check a pasted deal list against the Affinity pipeline list. Follow these
steps exactly.

**Environment:** this skill assumes the following env vars are set (see the
repo README):
- `AFFINITY_API_KEY` (required)
- `AFFINITY_WEB_BASE` (required, e.g. `https://yourfirm.affinity.co`)
- `DEALS_LIST_NAME` (optional, defaults to `Deals`)
- `GMAIL_USER` + `GMAIL_APP_PASSWORD` (optional, only if you want the email summary)

The companion script lives next to this file at
`$HOME/.claude/skills/dealflow-check/affinity_dealflow_check.py`.

## Step 1 — Parse the pasted list into candidates

The user will paste a list in any format. Each entry becomes one of two
candidate types — **company** (looked up in Affinity `/organizations`) or
**person** (looked up in Affinity `/persons`). Both are handled in a single
run.

Rules:

- **Split the input** on newlines, bullets (`•`, `-`, `*`, `·`), numbered
  prefixes (`1.`, `2)`, etc.), and semicolons. One entity per resulting
  entry.
- **Classify each entry as person or company:**
  - **Person** if the line contains a LinkedIn profile URL
    (`linkedin.com/in/<slug>/`), or if the only identifier is a person's
    name (e.g. "Ex-Parloa" without a company). Founders building unnamed
    / stealth companies still go through as persons.
  - **Company** if the line has a company URL, a named product/company in
    parentheses (e.g. "(Acme Robotics, early stage)"), a named product in
    prose ("Building NovaCorp, ~$1M ARR"), or a plain company name.
  - **If a line has BOTH a LinkedIn URL AND a named company** (e.g.
    "linkedin.com/in/jdoe/ (Acme Robotics, early stage)"), emit both —
    one person candidate and one company candidate.
- **For person entries**, extract:
  - The **person name**. Prefer an explicit name in the description. Otherwise
    derive from the LinkedIn slug: split on hyphens, title-case each part
    (`jane-doe` → "Jane Doe", `jean-pierre-example` → "Jean-Pierre Example").
    For single-token slugs (e.g. `jdoe`, `mjones`, username-style handles)
    — pass the slug verbatim (the matcher will try its best).
  - The **linkedin_url** (full URL, lowercased).
- **For company entries**, extract:
  - The **company name** — the first substantive phrase. Strip leading
    bullets/numbers, trailing commas/dashes, surrounding quotes, emojis,
    and descriptive suffixes like "(early stage)".
  - An **optional domain** — any token matching
    `\b[a-z0-9][a-z0-9-]*\.[a-z]{2,}(?:\.[a-z]{2,})?\b` on the same line.
    Lowercase; strip `https?://` and trailing slashes. If the line has a
    company URL, use its host.
- **Drop entries that are clearly NOT entities:**
  - Pure money strings like `$5M`, `€2m`, `£500k`.
  - Standalone round/stage words with no entity context: `seed`, `Series A`,
    `pre-seed`, `growth`.
  - Well-known investor names when they appear alone or as `led by X`:
    Sequoia, a16z, Accel, Index, Atomico, Balderton, Kindred, LocalGlobe,
    Notion Capital, Creandum, Lightspeed, General Catalyst, Insight,
    Bessemer, Greylock, NEA, GV, Khosla, Founders Fund, Point Nine.
  - Stealth-mode placeholders as company names (`Stealth`, `Project X`,
    `Confidential`, `Undisclosed`) — but if the entry also has a founder
    LinkedIn, still emit a person candidate for that.
  - Prior-employer names mentioned as background ("Ex-Meta", "ex-Hugging
    Face") — these are context, not deals.
- **De-duplicate** companies by case-insensitive normalized name; persons by
  LinkedIn URL if present, else by normalized full name.
- If the input has **no parseable entities**, print "No candidates parsed —
  check input format" and stop. Do NOT invoke the matcher.

**Echo the parsed list back** in a single compact line (or two — one per
type) so the user can catch parsing errors before any API calls:

```
Parsed 6 companies: AcmeAI, BlueOak Systems (blueoak.io), ...
Parsed 10 persons: Alice Example, Bob Example, Carol Example, ...
```

## Step 2 — Invoke the matcher

Build a JSON string with all candidates (companies and persons in the same
array), then pipe it to the script:

```bash
python3 "$HOME/.claude/skills/dealflow-check/affinity_dealflow_check.py" <<'JSON'
{"candidates": [
  {"type": "company", "name": "Acme", "domain": "acme.ai"},
  {"type": "person",  "name": "Jane Doe", "linkedin_url": "https://www.linkedin.com/in/jane-doe/"}
]}
JSON
```

The `type` field is required for persons (it disambiguates from companies
that happen to have no domain). For companies it can be omitted.

The script writes JSON to stdout with per-candidate results. Progress lines
go to stderr (one line per candidate). Parse the stdout JSON.

**First run warning:** the very first invocation fetches the full pipeline
list (may take 1–3 minutes for a large pipeline) and caches the result in
`~/.affinity_dealflow_check_cache.json` for 24h. Subsequent runs are fast.

If `AFFINITY_API_KEY` is missing, or the configured `DEALS_LIST_NAME` list
isn't found, the script errors out — surface that and stop.

## Step 3 — Decide & render terminal table

**Make the call yourself — do NOT batch-prompt the user to pick between
alternatives.** The verdict is "on pipeline vs. not" — NOT "exists in
Affinity vs. doesn't exist". Both signals are in the matcher's JSON (`tier`
for the name/domain match, `in_deals_list` for pipeline membership).

Decision rule (same for companies and persons):

- `in_deals_list == true` → **`✓` on pipeline.** Pipeline membership is
  itself a strong signal — even a WEAK name match becomes trustworthy when
  the associated org is already on the pipeline. For persons, `deals_company`
  tells you which associated org qualifies — show its name/URL in the row.
- `in_deals_list == false` → **`✗` new** (add to pipeline). If a matched
  record exists but isn't on the pipeline, still mark ✗ and annotate the row
  with the existing record so the user knows.
- `tier == "ERROR"` → `!` show the error; user reruns that row.

Render the table in **two sections** (companies first, then persons — skip a
section if empty). Within each section, order rows ✓ first, then ✗.

```
DEALFLOW-CHECK — N candidates · {on_deals} on pipeline · {new} new
─────────────────────────────────────────────────────────────────────────────────
COMPANIES
  ✓  Acme AI (acme.ai)   → Acme · acme.com       /companies/123 (on pipeline)
  ✗  Delta               → not on pipeline
  ✗  BetaCorp            → not on pipeline (in Affinity as "Beta Corp" /companies/789)

PERSONS
  ✓  Jane Doe            → Jane Doe     · assoc: Acme Robotics  /companies/...
  ✗  Someone Fakeo       → not on pipeline
─────────────────────────────────────────────────────────────────────────────────
```

For ✗ rows where a matched record exists but isn't on the pipeline, surface
the match info in parentheses — the user often wants to know "we have this
as an entity but haven't put it in the pipeline yet".

Pad input-name column to the longest-in-batch for alignment.

## Step 4 — Print the "Add to pipeline" list

List every `✗` row in original input order, grouped by type:

```
Not on pipeline (add these 3):
  Companies:
    Delta
    Zeta (zeta.io)
  Persons:
    Someone Fakeo
```

If the list is empty, print `All candidates are already on the pipeline.`
instead.

## Step 5 — Send HTML email summary (optional)

If `GMAIL_APP_PASSWORD` is set in the environment, send a styled email.
Otherwise, skip and print `GMAIL_APP_PASSWORD unset — skipping email.`

**Subject:** `Dealflow Check — N candidates · {today, e.g. "Mon Apr 20"}`
**To / From:** `$GMAIL_USER`

Sections (skip any that are empty): ON PIPELINE — COMPANIES, ON PIPELINE —
PERSONS, NEW — ADD TO PIPELINE (with companies and persons sub-grouped).

HTML card layout:

```html
<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;max-width:680px;margin:0 auto;padding:24px;background:#f9f9f9;color:#333;">
  <h2 style="color:#1a1a2e;margin-bottom:4px;">Dealflow Check</h2>
  <p style="color:#888;font-size:13px;margin-top:0;margin-bottom:24px;">{today} · N candidates · {on_deals} on pipeline · {new} new</p>

  <!-- Summary bar: 2 stat blocks (on pipeline / new) -->
  <div style="display:flex;gap:12px;margin-bottom:24px;">
    <div style="flex:1;text-align:center;padding:12px;background:#f0fdf4;border-radius:8px;">
      <div style="font-size:24px;font-weight:700;color:#16a34a;">{on_deals}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase;">On pipeline</div>
    </div>
    <div style="flex:1;text-align:center;padding:12px;background:#fef2f2;border-radius:8px;">
      <div style="font-size:24px;font-weight:700;color:#dc2626;">{new}</div>
      <div style="font-size:11px;color:#888;text-transform:uppercase;">New</div>
    </div>
  </div>

  <!-- ON PIPELINE — one compact row per input (only if on_deals > 0): -->
  <div style="font-size:11px;font-weight:700;color:#16a34a;letter-spacing:1.5px;text-transform:uppercase;margin:24px 0 10px 0;padding-bottom:6px;border-bottom:1px solid #d0f0d0;">ON PIPELINE ({on_deals})</div>
  <div style="background:#fff;border:1px solid #e8e8e8;border-radius:8px;padding:10px 14px;margin-bottom:6px;font-size:13px;">
    <span style="color:#16a34a;margin-right:6px;">&#10003;</span>
    <span style="color:#333;font-weight:600;">INPUT_NAME</span>
    <span style="color:#888;">→</span>
    <a href="AFFINITY_URL" style="color:#1a1a2e;text-decoration:none;font-weight:600;">MATCH_NAME</a>
    <span style="color:#888;font-size:12px;">· MATCH_DOMAIN</span>
  </div>

  <!-- NEW / NOT ON PIPELINE — simple list card (only if new > 0): -->
  <div style="font-size:11px;font-weight:700;color:#dc2626;letter-spacing:1.5px;text-transform:uppercase;margin:24px 0 10px 0;padding-bottom:6px;border-bottom:1px solid #f0d0d0;">NEW — ADD TO PIPELINE ({new})</div>
  <div style="background:#fef2f2;border:1px solid #f5c0c0;border-radius:8px;padding:14px 16px;">
    <div style="font-size:13px;color:#333;line-height:1.8;">
      <span style="color:#dc2626;margin-right:6px;">&#10007;</span>INPUT_NAME <span style="color:#888;">· DOMAIN</span>
    </div>
  </div>

</body>
</html>
```

**Send via SMTP:**

```bash
python3 - <<'PYEOF'
import smtplib, os, datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

GMAIL_USER = os.environ.get("GMAIL_USER", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")

if not GMAIL_USER or not GMAIL_APP_PASSWORD:
    print("SMTP_UNAVAILABLE")
else:
    today = datetime.date.today().strftime("%a %b %-d")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Dealflow Check — N_HERE candidates · {today}"
    msg["From"] = GMAIL_USER
    msg["To"] = GMAIL_USER
    msg.attach(MIMEText("""PLAIN_TEXT_HERE""", "plain"))
    msg.attach(MIMEText("""HTML_HERE""", "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_USER, GMAIL_USER, msg.as_string())
    print(f"Sent to {GMAIL_USER}")
PYEOF
```

Replace `N_HERE`, `PLAIN_TEXT_HERE`, and `HTML_HERE` with the real values.
The plain-text alternative should be the Step 3 terminal table plus the
Step 4 "Add to pipeline" list.

## Step 6 — Final terminal summary

One final line:

```
Done. N candidates · {on_deals} already on pipeline · {new} new. Emailed → {GMAIL_USER}
```

If email was skipped, drop the "Emailed" clause.
