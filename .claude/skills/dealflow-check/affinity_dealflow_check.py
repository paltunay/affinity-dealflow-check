#!/usr/bin/env python3
"""
affinity_dealflow_check.py — Check a list of deal candidates against
Affinity CRM's deal-pipeline list.

Reads candidates as JSON on stdin, writes results as JSON on stdout.

Each candidate is one of two types:
  - company: {"type": "company", "name": str, "domain": str?}
  - person:  {"type": "person", "name": str, "linkedin_url": str?}

(If "type" is omitted, inferred from presence of "domain" or "linkedin_url".)

For companies: up to 4 queries against /organizations (domain, name, compacted
name, first token). For persons: up to 3 queries against /persons (name,
hyphens-as-spaces, first+last-only). Each candidate is scored into one of
four tiers: EXACT, STRONG, WEAK, NONE. Early-exits on EXACT.

The verdict for each candidate is "on Deals list vs. not" — NOT "exists in
Affinity vs. doesn't exist". The Deals list is discovered by name (env var
DEALS_LIST_NAME, default "Deals"), its entity IDs are fetched once and
cached for 24h in ~/.affinity_dealflow_check_cache.json.

Environment variables (required):
  AFFINITY_API_KEY     — your Affinity API key
  AFFINITY_WEB_BASE    — e.g. https://yourfirm.affinity.co (for links)
Optional:
  DEALS_LIST_NAME      — name of the pipeline list, default "Deals"

Stdout (JSON):
  {"results": [{"input": ..., "tier": ..., "match": ..., "alternatives": ...,
                "in_deals_list": bool, "deals_company": {...} | null,
                "reason": ..., "api_calls": N}, ...],
   "deals_list_id": N, "deals_list_size": N,
   "total_api_calls": N, "errors": []}

Progress/debug → stderr.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

try:
    import requests
except ImportError:
    print("ERROR: `requests` not installed. Run: pip3 install requests",
          file=sys.stderr)
    sys.exit(1)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

AFFINITY_BASE = "https://api.affinity.co"
AFFINITY_WEB_BASE = os.environ.get("AFFINITY_WEB_BASE", "").rstrip("/") \
    or "https://app.affinity.co"
DEALS_LIST_NAME = os.environ.get("DEALS_LIST_NAME", "Deals")
CACHE_FILE = os.path.expanduser("~/.affinity_dealflow_check_cache.json")
CACHE_TTL_HOURS = 24

STOPWORDS = {"ai", "labs", "inc", "ltd", "gmbh", "technologies", "tech",
             "io", "the", "a", "llc", "ag", "sas", "bv", "corp",
             "corporation", "company"}
SUFFIX_DROPS = {"ai", "labs", "inc", "technologies", "tech", "io"}
WEAK_JACCARD_THRESHOLD = 0.5

# Populated by main() before candidate processing.
DEALS_LIST_ID = None
DEALS_ORGS = {}


# ---------------------------------------------------------------------------
# Affinity HTTP helpers
# ---------------------------------------------------------------------------

def _af_headers():
    key = os.environ.get("AFFINITY_API_KEY", "")
    if not key:
        print("ERROR: AFFINITY_API_KEY not set. Get one at "
              "https://app.affinity.co/settings/api.", file=sys.stderr)
        sys.exit(1)
    token = base64.b64encode(f":{key}".encode()).decode()
    return {"Authorization": f"Basic {token}",
            "Content-Type": "application/json"}


def af_get(path, params=None, _retries=5):
    """HTTP GET against the Affinity API with 429 retry + backoff."""
    delay = 2
    for attempt in range(_retries):
        r = requests.get(f"{AFFINITY_BASE}{path}", params=params,
                         headers=_af_headers(), timeout=30)
        if r.status_code == 429:
            wait = delay * (2 ** attempt)
            print(f"  [affinity] rate-limited, waiting {wait}s...",
                  file=sys.stderr)
            time.sleep(wait)
            continue
        if not r.ok:
            print(f"  [affinity] {r.status_code} {r.text[:200]}",
                  file=sys.stderr)
            return None
        return r.json()
    print(f"  [affinity] gave up after {_retries} retries for {path}",
          file=sys.stderr)
    return None


def af_get_all_pages(path, params=None, key="list_entries"):
    """Paginate an Affinity endpoint that uses page_token."""
    params = dict(params or {})
    params["page_size"] = 500
    results = []
    while True:
        data = af_get(path, params)
        if data is None:
            break
        items = data if isinstance(data, list) else data.get(
            key, data.get("organizations", data.get("persons", [])))
        results.extend(items)
        next_token = data.get("next_page_token") if isinstance(data, dict) else None
        if not next_token:
            break
        params["page_token"] = next_token
    return results


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

_TLD_RE = re.compile(
    r"\.(ai|io|com|co|app|tech|dev|xyz|net|org|eu|de|fr|uk|me|one)$")
_LEGAL_SUFFIXES = (" gmbh", " inc", " ltd", " llc", " ag", " sas", " bv")


def normalize(name):
    """Lowercase, strip common TLDs and legal suffixes, strip dots/whitespace."""
    s = (name or "").lower().strip()
    s = _TLD_RE.sub("", s)
    for suffix in _LEGAL_SUFFIXES:
        s = s.replace(suffix, "")
    return s.replace(".", "").strip()


def tokens(name):
    """Tokenize a normalized name, dropping stopwords."""
    n = normalize(name or "")
    return {t for t in n.split() if t and t not in STOPWORDS}


def compact(name):
    """Normalize + strip all whitespace. 'Unite Labs' -> 'unitelabs'."""
    return normalize(name or "").replace(" ", "")


def second_level_domain(domain):
    """Return the second-level part of a domain (acme from acme.ai)."""
    if not domain:
        return ""
    parts = [p for p in domain.lower().strip().split(".") if p]
    if len(parts) >= 2:
        return parts[-2]
    return parts[0] if parts else ""


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def drop_trailing_suffix(name):
    """If the last token is in SUFFIX_DROPS, drop it."""
    toks = normalize(name or "").split()
    if len(toks) >= 2 and toks[-1] in SUFFIX_DROPS:
        return " ".join(toks[:-1])
    return " ".join(toks)


# ---------------------------------------------------------------------------
# Deals-list cache — the skill's verdict is "on Deals list", not "in Affinity"
# ---------------------------------------------------------------------------

def _load_cache():
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE) as f:
            data = json.load(f)
        fetched_at = datetime.fromisoformat(
            data["fetched_at"].replace("Z", "+00:00"))
        age_h = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 3600
        if age_h > CACHE_TTL_HOURS:
            return None
        return data
    except Exception:  # noqa: BLE001
        return None


def _save_cache(list_id, org_map):
    payload = {
        "deals_list_id": list_id,
        "deals_list_name": DEALS_LIST_NAME,
        "deals_orgs": {str(k): v for k, v in org_map.items()},
        "fetched_at": datetime.now(timezone.utc).isoformat().replace(
            "+00:00", "Z"),
    }
    with open(CACHE_FILE, "w") as f:
        json.dump(payload, f)


def _discover_deals_list_id():
    """Find the configured pipeline list by name."""
    lists = af_get("/lists") or []
    items = lists if isinstance(lists, list) else lists.get("lists", [])
    target = DEALS_LIST_NAME.strip().lower()
    for l in items:
        if (l.get("name") or "").strip().lower() == target:
            return l["id"]
    # Fallback: any org-type list containing the target substring.
    for l in items:
        name = (l.get("name") or "").lower()
        if target in name and l.get("type") == 1:
            return l["id"]
    return None


def _fetch_deals_orgs(list_id):
    """Return {org_id: org_name} for every list entry."""
    print(f"  [deals] fetching '{DEALS_LIST_NAME}' list entries "
          f"(list_id={list_id})...", file=sys.stderr)
    entries = af_get_all_pages(
        f"/lists/{list_id}/list-entries", key="list_entries")
    orgs = {}
    for e in entries:
        oid = e.get("entity_id")
        entity = e.get("entity") if isinstance(e.get("entity"), dict) else {}
        if oid is None:
            oid = entity.get("id")
        if oid is not None:
            orgs[oid] = entity.get("name") or ""
    print(f"  [deals] loaded {len(orgs)} org entries", file=sys.stderr)
    return orgs


def get_deals_index(force_refresh=False):
    """
    Return (list_id, {org_id: org_name}) for the Deals pipeline. Cached
    for 24h in CACHE_FILE.
    """
    if not force_refresh:
        cached = _load_cache()
        if cached and cached.get("deals_list_name") == DEALS_LIST_NAME:
            list_id = cached.get("deals_list_id")
            orgs = {int(k): v for k, v in (cached.get("deals_orgs") or {}).items()}
            print(f"  [deals] using cache ({len(orgs)} orgs, fetched "
                  f"{cached.get('fetched_at')})", file=sys.stderr)
            return list_id, orgs

    list_id = _discover_deals_list_id()
    if not list_id:
        print(f"ERROR: could not find a list named '{DEALS_LIST_NAME}' in "
              f"Affinity. Set DEALS_LIST_NAME env var to the exact list name.",
              file=sys.stderr)
        return None, {}
    orgs = _fetch_deals_orgs(list_id)
    _save_cache(list_id, orgs)
    return list_id, orgs


# ---------------------------------------------------------------------------
# Organization search + scoring
# ---------------------------------------------------------------------------

def query_orgs(term):
    data = af_get("/organizations", {"term": term, "page_size": 10})
    if not data:
        return []
    return data.get("organizations", []) or []


def org_all_domains(org):
    out = set()
    primary = (org.get("domain") or "").lower().strip()
    if primary:
        out.add(primary)
    for d in (org.get("domains") or []):
        if d:
            out.add(d.lower().strip())
    return out


def org_snapshot(org):
    return {
        "id": org.get("id"),
        "name": org.get("name") or "",
        "domain": org.get("domain") or "",
        "domains": sorted(org_all_domains(org)),
        "affinity_url": f"{AFFINITY_WEB_BASE}/companies/{org.get('id')}",
    }


def score_candidate(input_name, input_domain, orgs):
    if not orgs:
        return "NONE", None, [], "no Affinity results"

    input_name_norm = normalize(input_name or "")
    input_tokens = tokens(input_name)
    input_domain_l = (input_domain or "").lower().strip()
    input_sld = second_level_domain(input_domain)

    if input_domain_l:
        for org in orgs:
            if input_domain_l in org_all_domains(org):
                return ("EXACT", org, [],
                        f"input domain {input_domain_l} matched org.domains")

    name_matches = [o for o in orgs
                    if normalize(o.get("name") or "") == input_name_norm
                    and input_name_norm]
    if len(name_matches) == 1:
        return ("EXACT", name_matches[0], [],
                f"normalized name exact match: '{input_name_norm}'")
    if len(name_matches) > 1:
        alts = [(o, "normalized name match (ambiguous)")
                for o in name_matches[1:]]
        return ("STRONG", name_matches[0], alts,
                f"multiple orgs share normalized name '{input_name_norm}'")

    input_compact = compact(input_name)
    if input_compact:
        compact_matches = [o for o in orgs
                           if compact(o.get("name") or "") == input_compact]
        if len(compact_matches) == 1:
            return ("STRONG", compact_matches[0], [],
                    f"compacted name match: '{input_compact}'")
        if len(compact_matches) > 1:
            alts = [(o, "compacted name match (ambiguous)")
                    for o in compact_matches[1:]]
            return ("STRONG", compact_matches[0], alts,
                    f"multiple orgs share compacted name '{input_compact}'")

    stripped_input = drop_trailing_suffix(input_name)
    weak_candidates = []
    for org in orgs:
        org_tokens = tokens(org.get("name") or "")
        overlap = jaccard(input_tokens, org_tokens)
        sld_hit = False
        if input_sld:
            for d in org_all_domains(org):
                if second_level_domain(d) == input_sld:
                    sld_hit = True
                    break
        stripped_org = drop_trailing_suffix(org.get("name") or "")
        suffix_hit = bool(stripped_input) and stripped_input == stripped_org
        reason_parts = []
        score = 0.0
        if suffix_hit:
            reason_parts.append(f"suffix-drop match '{stripped_input}'")
            score = max(score, 0.7)
        if overlap >= WEAK_JACCARD_THRESHOLD:
            reason_parts.append(f"token overlap {overlap:.2f}")
            score = max(score, overlap)
        if sld_hit:
            reason_parts.append(f"shared SLD '{input_sld}'")
            score = max(score, 0.6)
        if score > 0:
            weak_candidates.append((score, org, ", ".join(reason_parts)))

    weak_candidates.sort(key=lambda x: x[0], reverse=True)

    if weak_candidates:
        _, best_org, best_reason = weak_candidates[0]
        alts = [(o, r) for (_, o, r) in weak_candidates[1:4]]
        return ("WEAK", best_org, alts, best_reason)

    return ("NONE", None, [], "no candidates met WEAK threshold")


def match_candidate(input_name, input_domain):
    """Run up to 4 Affinity queries and score. Early-exit on EXACT."""
    name = (input_name or "").strip()
    domain = (input_domain or "").strip().lower() or None
    name_norm = normalize(name)
    name_compact = compact(name)
    name_tokens = [t for t in name_norm.split()
                   if t and t not in SUFFIX_DROPS]
    api_calls = 0
    pool = {}
    queried_terms = set()

    def query_if_new(term):
        nonlocal api_calls
        if not term or term in queried_terms:
            return
        queried_terms.add(term)
        api_calls += 1
        for o in query_orgs(term):
            oid = o.get("id")
            if oid is not None and oid not in pool:
                pool[oid] = o

    def score_now():
        return score_candidate(name, domain, list(pool.values()))

    if domain:
        query_if_new(domain)
        for o in pool.values():
            if domain in org_all_domains(o):
                tier, match, alts, reason = score_now()
                return _pack(name, domain, tier, match, alts, reason, api_calls)

    query_if_new(name)
    tier, match, alts, reason = score_now()
    if tier == "EXACT":
        return _pack(name, domain, tier, match, alts, reason, api_calls)

    if name_compact and name_compact != name_norm:
        query_if_new(name_compact)
        tier, match, alts, reason = score_now()
        if tier == "EXACT":
            return _pack(name, domain, tier, match, alts, reason, api_calls)

    if name_tokens and name_tokens[0] != name_norm:
        query_if_new(name_tokens[0])
        tier, match, alts, reason = score_now()

    return _pack(name, domain, tier, match, alts, reason, api_calls)


def _pack(name, domain, tier, match, alts, reason, api_calls):
    in_deals = bool(match and match.get("id") in DEALS_ORGS)
    return {
        "input": {"name": name, "domain": domain},
        "type": "company",
        "tier": tier,
        "match": org_snapshot(match) if match else None,
        "alternatives": [
            {**org_snapshot(o), "_reason": r} for (o, r) in alts
        ],
        "in_deals_list": in_deals,
        "reason": reason,
        "api_calls": api_calls,
    }


# ---------------------------------------------------------------------------
# Person search + scoring
# ---------------------------------------------------------------------------

def query_persons(term):
    data = af_get("/persons", {"term": term, "page_size": 10})
    if not data:
        return []
    return data.get("persons", []) or []


def person_full_name(p):
    return f"{p.get('first_name') or ''} {p.get('last_name') or ''}".strip()


def person_snapshot(p):
    email = p.get("primary_email") or (p.get("emails") or [None])[0]
    return {
        "id": p.get("id"),
        "name": person_full_name(p),
        "first_name": p.get("first_name") or "",
        "last_name": p.get("last_name") or "",
        "email": email or "",
        "affinity_url": f"{AFFINITY_WEB_BASE}/persons/{p.get('id')}",
    }


def _person_tokens(s):
    """Tokenize a name, splitting hyphens as spaces."""
    return [t for t in normalize(s or "").replace("-", " ").split() if t]


def score_person(input_name, persons):
    if not persons:
        return "NONE", None, [], "no Affinity results"

    input_norm = normalize(input_name or "")
    input_tokens_list = _person_tokens(input_name)
    if not input_tokens_list:
        return "NONE", None, [], "empty input name"

    input_first = input_tokens_list[0]
    input_last_candidates = set(input_tokens_list[1:]) or {input_first}

    full_matches = [p for p in persons
                    if normalize(person_full_name(p)) == input_norm]
    if len(full_matches) == 1:
        return ("EXACT", full_matches[0], [],
                f"full-name exact match: '{input_norm}'")
    if len(full_matches) > 1:
        alts = [(p, "same full name") for p in full_matches[1:]]
        return ("STRONG", full_matches[0], alts,
                f"multiple persons share full name '{input_norm}'")

    fl_matches = []
    for p in persons:
        p_first_toks = _person_tokens(p.get("first_name") or "")
        p_last_toks = set(_person_tokens(p.get("last_name") or ""))
        if not p_first_toks or not p_last_toks:
            continue
        first_ok = p_first_toks[0] == input_first
        last_ok = bool(input_last_candidates & p_last_toks)
        if first_ok and last_ok:
            fl_matches.append(p)
    if len(fl_matches) == 1:
        return ("STRONG", fl_matches[0], [],
                "first+last token match (compound/hyphen variation)")
    if len(fl_matches) > 1:
        alts = [(p, "first+last token match") for p in fl_matches[1:]]
        return ("STRONG", fl_matches[0], alts,
                f"multiple persons match first='{input_first}'")

    last_matches = []
    for p in persons:
        p_last_toks = set(_person_tokens(p.get("last_name") or ""))
        if input_last_candidates & p_last_toks:
            last_matches.append(p)
    if last_matches:
        best = last_matches[0]
        alts = [(p, "last name match") for p in last_matches[1:4]]
        return ("WEAK", best, alts,
                f"last-name-only match on {sorted(input_last_candidates)}")

    return ("NONE", None, [], "no candidates met WEAK threshold")


def match_person(input_name, linkedin_url):
    """Run up to 3 queries against /persons and score."""
    name = (input_name or "").strip()
    linkedin = (linkedin_url or "").strip()
    api_calls = 0
    pool = {}
    queried = set()

    def query_if_new(term):
        nonlocal api_calls
        term = (term or "").strip()
        if not term or term.lower() in queried:
            return
        queried.add(term.lower())
        api_calls += 1
        for p in query_persons(term):
            pid = p.get("id")
            if pid is not None and pid not in pool:
                pool[pid] = p

    query_if_new(name)
    tier, match, alts, reason = score_person(name, list(pool.values()))
    if tier == "EXACT":
        return _pack_person(name, linkedin, tier, match, alts, reason, api_calls)

    if "-" in name:
        query_if_new(name.replace("-", " "))
        tier, match, alts, reason = score_person(name, list(pool.values()))
        if tier == "EXACT":
            return _pack_person(name, linkedin, tier, match, alts, reason,
                                api_calls)

    toks = [t for t in normalize(name).replace("-", " ").split() if t]
    if len(toks) >= 2:
        for last in reversed(toks[1:]):
            query_if_new(f"{toks[0]} {last}")
            tier, match, alts, reason = score_person(name, list(pool.values()))
            if tier in ("EXACT", "STRONG"):
                break

    return _pack_person(name, linkedin, tier, match, alts, reason, api_calls)


def _pack_person(name, linkedin, tier, match, alts, reason, api_calls):
    deals_company = None
    api_extra = 0
    if match and match.get("id"):
        # Fetch person detail for organization_ids, then check against Deals.
        detail = af_get(f"/persons/{match['id']}")
        api_extra = 1
        org_ids = (detail or {}).get("organization_ids") or []
        for oid in org_ids:
            if oid in DEALS_ORGS:
                deals_company = {
                    "id": oid,
                    "name": DEALS_ORGS.get(oid) or "",
                    "affinity_url": f"{AFFINITY_WEB_BASE}/companies/{oid}",
                }
                break
    return {
        "input": {"name": name, "linkedin_url": linkedin or None},
        "type": "person",
        "tier": tier,
        "match": person_snapshot(match) if match else None,
        "alternatives": [
            {**person_snapshot(p), "_reason": r} for (p, r) in alts
        ],
        "in_deals_list": deals_company is not None,
        "deals_company": deals_company,
        "reason": reason,
        "api_calls": api_calls + api_extra,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global DEALS_LIST_ID, DEALS_ORGS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-cache", action="store_true",
                        help="Force re-fetch the Deals list (ignore 24h cache)")
    args = parser.parse_args()

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"ERROR: invalid JSON on stdin: {e}", file=sys.stderr)
        sys.exit(2)

    candidates = payload.get("candidates") or []
    if not isinstance(candidates, list):
        print("ERROR: 'candidates' must be a list", file=sys.stderr)
        sys.exit(2)

    DEALS_LIST_ID, DEALS_ORGS = get_deals_index(force_refresh=args.refresh_cache)

    results = []
    errors = []
    total_calls = 0

    for i, cand in enumerate(candidates):
        try:
            if not isinstance(cand, dict):
                errors.append({"index": i, "error": "candidate must be an object"})
                continue
            name = cand.get("name")
            domain = cand.get("domain")
            linkedin = cand.get("linkedin_url")
            ctype = cand.get("type")
            if not ctype:
                ctype = "person" if linkedin else "company"

            if ctype == "person":
                if not name:
                    errors.append({"index": i, "error": "person candidate needs a name"})
                    continue
                print(f"  [{i + 1}/{len(candidates)}] (person) {name}",
                      file=sys.stderr)
                res = match_person(name, linkedin or "")
            else:
                if not name and not domain:
                    errors.append({"index": i, "error": "empty candidate"})
                    continue
                print(f"  [{i + 1}/{len(candidates)}] {name or domain}",
                      file=sys.stderr)
                res = match_candidate(name or "", domain or "")

            total_calls += res.get("api_calls", 0)
            results.append(res)
        except Exception as e:  # noqa: BLE001
            errors.append({"index": i,
                           "name": cand.get("name") if isinstance(cand, dict) else None,
                           "error": str(e)})
            results.append({
                "input": cand if isinstance(cand, dict) else {"raw": str(cand)},
                "type": cand.get("type", "company") if isinstance(cand, dict) else "company",
                "tier": "ERROR",
                "match": None,
                "alternatives": [],
                "in_deals_list": False,
                "reason": str(e),
                "api_calls": 0,
            })

    out = {
        "results": results,
        "deals_list_id": DEALS_LIST_ID,
        "deals_list_size": len(DEALS_ORGS),
        "total_api_calls": total_calls,
        "errors": errors,
    }
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
