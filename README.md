# affinity-dealflow-check

A [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) skill
that takes a messy deal list (pasted from WhatsApp, email, Slack, etc.) and
tells you, per candidate, whether it's already on your Affinity CRM pipeline
list — or whether you should add it.

Handles **both companies and founders** in a single pass:

- Companies match by name or domain against Affinity `/organizations`.
- Founders match by LinkedIn-derived name against Affinity `/persons`. A
  founder qualifies as "already on the pipeline" if any of their associated
  companies is.

The matching is deliberately fuzzy-tolerant — it handles hyphen variants
(`Alex Smith-Patel` ↔ `Alex Smith`), CamelCase compacting (`Acme Labs` ↔
`AcmeLabs`), TLD/legal-suffix stripping, and common investor/noise filtering
— so a copy-pasted WhatsApp dealflow message "just works".

## Example

Paste something like this as the skill argument:

```
Pre-Seed:
US - AcmeAI - Agentic workflow platform - 5m round -> https://www.linkedin.com/in/alice-example
UK - BlueOak - Industrial sensor network - 2m round -> https://www.linkedin.com/in/bob-example
DE - CypressHealth - Clinical trial ops - 3m round -> https://www.linkedin.com/in/carol-example
```

The skill will:

1. Parse each row into a company candidate + a person candidate (founder).
2. Query your Affinity pipeline for each, with fuzzy fallbacks.
3. Show a ✓ / ✗ table grouped by type, plus the ready-to-paste "add these"
   list.
4. Optionally email a styled HTML summary.

Sample output:

```
DEALFLOW-CHECK — 6 candidates · 5 on pipeline · 1 new
────────────────────────────────────────────────────────────
COMPANIES
  ✓  BlueOak        → BlueOak Systems · blueoak.io     /companies/NNN (on pipeline)
  ✗  CypressHealth  → not on pipeline (in Affinity as "Cypress Health" /companies/NNN, add to pipeline)
  ✗  AcmeAI         → not found

PERSONS
  ✓  Alice Example     → Alice Example       · assoc: AcmeAI Stealth    /companies/NNN
  ✓  Bob Example       → Bob Example         · assoc: BlueOak Systems   /companies/NNN
  ✓  Carol Example     → Carol Example       · assoc: Cypress Health    /companies/NNN
────────────────────────────────────────────────────────────
```

Note how the `AcmeAI` company lookup fails but the `Alice Example` founder
lookup saves it — her associated org `AcmeAI Stealth` is on the pipeline,
so the deal is correctly marked as tracked.

## Install

You'll need Claude Code installed, plus Python 3.9+ with `requests`.

```bash
# 1. Clone into a scratch directory
git clone https://github.com/paltunay/affinity-dealflow-check.git
cd affinity-dealflow-check

# 2. Copy the skill into your user-global Claude Code skills directory
mkdir -p ~/.claude/skills
cp -r .claude/skills/dealflow-check ~/.claude/skills/

# 3. Install the one dependency
pip3 install requests
```

## Configure

Set these env vars (e.g. in `~/.zshrc` or `~/.bashrc`):

```bash
# Required
export AFFINITY_API_KEY="your-api-key"        # https://app.affinity.co/settings/api
export AFFINITY_WEB_BASE="https://yourfirm.affinity.co"  # for clickable links in output

# Optional
export DEALS_LIST_NAME="Deals"                 # default: "Deals" — change to match your pipeline list name
export GMAIL_USER="you@yourfirm.com"           # for the optional email summary
export GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"  # https://support.google.com/mail/answer/185833
```

**Finding your pipeline list name:** if your deal pipeline isn't called
"Deals", look at its name in the Affinity UI — the string in the sidebar
under Lists is what goes into `DEALS_LIST_NAME`. The skill does a
case-insensitive match.

## Use

In any Claude Code session:

```
/dealflow-check
<paste your list here>
```

The skill parses the list, queries Affinity, and prints a decision table.
First run fetches the full pipeline list and caches it in
`~/.affinity_dealflow_check_cache.json` (refreshed every 24h — use
`--refresh-cache` on the underlying script to force a re-fetch).

## How it works under the hood

The heavy lifting happens in
`affinity_dealflow_check.py`, a standalone script that reads candidates as
JSON on stdin and writes results as JSON on stdout. You can invoke it
directly outside Claude Code if you want to use it as a library:

```bash
python3 ~/.claude/skills/dealflow-check/affinity_dealflow_check.py <<'JSON'
{"candidates": [
  {"type": "company", "name": "Acme", "domain": "acme.ai"},
  {"type": "person",  "name": "Jane Doe",
   "linkedin_url": "https://www.linkedin.com/in/jane-doe/"}
]}
JSON
```

### Matching strategy

**Companies** — up to 4 `/organizations?term=...` queries per candidate,
stopping early on an exact match:

1. Query by domain (if provided).
2. Query by name.
3. Query by compacted name (`Unite Labs` → `unitelabs`).
4. Query by first significant token (catches shorter Affinity records).

Tiers: `EXACT` (domain or normalized-name equals), `STRONG` (compacted or
multiple same-name), `WEAK` (token overlap ≥ 0.5 or shared second-level
domain), `NONE`.

**Persons** — up to 3 `/persons?term=...` queries:

1. Query by name as given.
2. Query with hyphens as spaces.
3. Query first-name + each individual last-token (catches compound last
   names like `Smith-Patel` → `Smith`).

Then one `/persons/<id>` call per matched person to fetch
`organization_ids[]`, checked against the pipeline set.

### Decision rule

The skill collapses all of that into a binary call:

- `in_deals_list == true` → ✓ already on pipeline (even if the name match
  was only WEAK — pipeline membership is itself strong evidence the match
  is right)
- `in_deals_list == false` → ✗ add to pipeline (annotate with the
  non-pipeline Affinity record if one exists)

It never pauses to ask the user which of N plausible matches is the right
one. Duplicates in your Affinity are your Affinity's problem to clean up
separately.

## Requirements

- Python 3.9+
- `requests`
- Claude Code
- An Affinity account with API access

## License

MIT — see [LICENSE](LICENSE).
