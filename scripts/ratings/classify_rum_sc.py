#!/usr/bin/env python3
"""Classify catalog rums (`spirit_products` where category = 'rum') using the
Smuggler's Cove taxonomy (categories 1-8 + named unnumbered SC styles).

Free by default: classifies with the name rules below only, writes a review CSV
to scripts/ratings/batches/rum_sc_review.csv, and saves nothing. --ai also asks
Haiku about the rums the rules don't cover (paid). --apply saves the proposals
and refreshes spirit_consensus.

Usage:
  python3 scripts/ratings/classify_rum_sc.py               # free: name rules, review CSV
  python3 scripts/ratings/classify_rum_sc.py --ai          # paid: rules + Haiku for the rest
  python3 scripts/ratings/classify_rum_sc.py --apply       # save what the rules found
  python3 scripts/ratings/classify_rum_sc.py --ai --apply  # save rules + Haiku results
  python3 scripts/ratings/classify_rum_sc.py --all         # re-evaluate rows already set

Python 3.9+, standard library only.
"""
import argparse
import collections
import csv
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(SCRIPT_DIR, "..", ".."))

SC_CATEGORIES = (
    "1", "2", "3", "4", "5", "6", "7", "8",
    "pot_unaged", "pot_aged", "column_lightly_aged", "black_pot", "cane_other", "flavored",
)
SC_LABELS = {
    "1": "1 Pot Still Lightly Aged",
    "2": "2 Blended Lightly Aged",
    "3": "3 Blended Aged",
    "4": "4 Column Still Aged",
    "5": "5 Black Blended",
    "6": "6 Black Blended Overproof",
    "7": "7 Cane AOC Martinique Agricole Blanc",
    "8": "8 Cane AOC Martinique Agricole Vieux",
    "pot_unaged": "PU Pot Still Unaged",
    "pot_aged": "PA Pot Still Aged",
    "column_lightly_aged": "CL Column Still Lightly Aged",
    "black_pot": "BP Black Pot Still",
    "cane_other": "CA Other Cane / Cachaca / Clairin",
    "flavored": "FL Flavored / Spiced",
}

# Curated deterministic rules from Smuggler's Cove (checked top-to-bottom, so
# the first match wins). Flavored comes first: "Foursquare Spiced" or "Kraken
# Black Spiced" must not be filed under the producer's or the color's category.
SEED_RULES = [
    # FL Flavored / Spiced
    (r"\b(?:stiggins'? fancy|pineapple|spiced|coconut|mango|banana|captain morgan|sailor jerry|malibu|bumbu|koloa.*coconut)\b", "flavored"),
    # 6 Black Blended Overproof
    (r"\b(?:o\.?f\.?t\.?d\.?|lemon hart 151|hamilton 151|goslings? 151|plant(?:ation|eray) o\.?f\.?t\.?d)\b", "6"),
    (r"\b151\b.*\b(?:demerara|black|dark|guyana)\b|\b(?:demerara|black|dark|guyana)\b.*\b151\b", "6"),
    # BP Black Pot Still (must precede generic black blended)
    (r"\bhamilton\b.*\bpot still black\b|\bhamilton jamaica(?:n)? black\b", "black_pot"),
    # 5 Black Blended
    (r"\b(?:coruba|goslings? black seal|myers'?s?\b.*\bdark|lemon hart 1804|hamilton 86|blackwell|cruzan black strap|kraken)\b", "5"),
    # PU Pot Still Unaged
    (r"\b(?:wray\s*(?:and|&)\s*nephew.*overproof|rum fire|hampden.*rum fire|charley'?s j\.?b\.?|monymusk.*overproof|the funk)\b", "pot_unaged"),
    # 1 Pot Still Lightly Aged
    (r"\b(?:smith\s*(?:and|&)\s*cross|doctor bird|hamilton.*pot still gold|hamilton.*pot still blonde)\b", "1"),
    # PA Pot Still Aged / Long Aged
    (r"\b(?:hampden estate|worthy park|st\.?\s*nicholas abbey|forsyths?|velier.*foursquare.*pot)\b", "pot_aged"),
    (r"\bsingle estate reserve\b.*\bworthy park\b", "pot_aged"),
    # 7 Cane AOC Martinique Rhum Agricole Blanc
    (r"\b(?:rhum\s*j\.?m|clement|la favorite|neisson|trois rivieres|bally|saint james|depaz|bielle)\b.*\b(?:blanc|canne bleue|premiere canne|110|50|55)\b", "7"),
    # 8 Cane AOC Martinique Rhum Agricole Vieux
    (r"\b(?:rhum\s*j\.?m|clement|la favorite|neisson|trois rivieres|bally|saint james|depaz)\b.*\b(?:vsop|vieux|xo|hors d'?age|ambr[eé]|gold|eleve sous bois|reserve)\b", "8"),
    # 2 Blended Lightly Aged
    (r"\b(?:probitas|veritas|plant(?:ation|eray) 3 stars?|banks 5 island|appleton.*signature|el dorado 3|real mccoy 3|ten to one white|denizen aged white|koloa kauai white)\b", "2"),
    # 3 Blended Aged
    (r"\b(?:appleton estate\s*(?:8|12|15|21|rare blend)|el dorado\s*(?:5|8|12|15|21)|doorly'?s|denizen merchant'?s reserve|real mccoy\s*(?:5|12|14)|mount gay\s*(?:eclipse|black barrel|xo)|pusser'?s|plant(?:ation|eray)\s*(?:5 year|xaymaca|xo)|r\.?l\.?\s*seale|foursquare|chairmans? reserve|diplomatico.*mantuano|kirk and sweeney)\b", "3"),
    # 4 Column Still Aged
    (r"\b(?:bacardi\s*(?:8|ocho|4|anejo|reserva|10)|flor de cana\s*(?:5|7|12|14|18|25)|angostura\s*(?:5|7|1919|1824)|don q\s*(?:anejo|gran anejo|reserva|7)|havana club\s*(?:7|anejo|seleccion)|brugal\s*(?:anejo|xv|1888)|ron del barrilito|zacapa|zaya|botran|santa teresa|diplomatico reserva exclusiva|cana brava 7|scarlet ibis|selvarey cacao)\b", "4"),
    # CL Column Still Lightly Aged
    (r"\b(?:bacardi superior|don q cristal|flor de cana 4|cana brava|cruzan aged light|caliche)\b", "column_lightly_aged"),
    # CA Other Cane (Cachaca, Clairin, Barbancourt, Non-AOC cane juice)
    (r"\b(?:cachaca|leblon|novo fogo|avua|yaguara|clairin|barbancourt|paranubes|urapan|charanda|copalli)\b", "cane_other"),
]
COMPILED_SEEDS = [(re.compile(pat, re.I), cat) for pat, cat in SEED_RULES]


def _ssl_context():
    """python.org's macOS Python ships no CA certificates until its 'Install
    Certificates' step runs; fall back to the bundle macOS has. Never turn
    verification off: these requests carry the secret key."""
    ctx = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not (paths.cafile or paths.capath) and os.path.exists("/etc/ssl/cert.pem"):
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


SSL_CTX = _ssl_context()


def load_creds():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SECRET_KEY")
    ai_key = os.environ.get("ANTHROPIC_API_KEY")
    for fname in ("notes.md", ".env.local"):
        path = os.path.join(REPO, fname)
        try:
            text = open(path).read()
        except OSError:
            continue
        if fname == "notes.md":
            m = re.search(r"Project URL:\s*(\S+)", text)
            url = url or (m.group(1) if m else None)
            m = re.search(r"Secret Key:\s*(sb_secret_\S+)", text)
            key = key or (m.group(1) if m else None)
        else:
            for line in text.splitlines():
                k, _, v = line.strip().partition("=")
                v = v.strip().strip('"').strip("'")
                if k == "SUPABASE_URL":
                    url = url or v
                elif k == "SUPABASE_SECRET_KEY":
                    key = key or v
                elif k == "ANTHROPIC_API_KEY":
                    ai_key = ai_key or v
    if not url or not key:
        sys.exit("Missing SUPABASE_URL / SUPABASE_SECRET_KEY (env, notes.md, or .env.local).")
    return url.rstrip("/"), key, ai_key


def sb_request(base_url, key, method, path, body=None, extra_headers=None):
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def fetch_rums(base_url, key, include_all=False):
    rows = []
    offset = 0
    page = 1000
    filt = "&rum_sc_category=is.null" if not include_all else ""
    while True:
        path = (
            "/rest/v1/spirit_products"
            "?select=id,canonical_name,producer,country,region,age_years,abv,rum_sc_category"
            f"&category=eq.rum{filt}&order=canonical_name.asc"
        )
        batch = sb_request(
            base_url, key, "GET", path,
            extra_headers={"Range-Unit": "items", "Range": f"{offset}-{offset + page - 1}"},
        ) or []
        rows.extend(batch)
        if len(batch) < page:
            break
        offset += page
    return rows


def match_seed(row):
    text = " ".join(str(x) for x in (row.get("canonical_name"), row.get("producer")) if x)
    for regex, cat in COMPILED_SEEDS:
        if regex.search(text):
            return cat
    return None


SYSTEM_PROMPT = """You classify rum bottles into Martin & Rebecca Cate's Smuggler's Cove rum categories. Call classify_rums once with every id provided.

Allowed categories:
- "1": Pot Still Lightly Aged (molasses, 100% pot still, 1-4 yrs e.g. Smith & Cross, Doctor Bird)
- "2": Blended Lightly Aged (molasses, pot+column blend, 1-4 yrs, often filtered clear e.g. Probitas, Appleton Signature, Plantation 3 Stars)
- "3": Blended Aged (molasses, pot+column blend, 5+ yrs e.g. Appleton 12, El Dorado 12, Doorly's 12, Mount Gay XO, Foursquare)
- "4": Column Still Aged (molasses, column still, 5+ yrs, cleaner Spanish style e.g. Bacardi 8, Flor de Cana 7/12, Don Q Anejo, Angostura 1919)
- "5": Black Blended (dark caramel/molasses-colored standard proof e.g. Goslings Black Seal, Coruba, Myers's Dark, Hamilton 86)
- "6": Black Blended Overproof (dark blended >=102 proof / 51% ABV e.g. Lemon Hart 151, Hamilton 151, Plantation O.F.T.D.)
- "7": Cane AOC Martinique Agricole Blanc (unaged AOC Martinique sugarcane juice)
- "8": Cane AOC Martinique Agricole Vieux (aged AOC Martinique sugarcane juice)
- "pot_unaged": Pot Still Unaged (e.g. Wray & Nephew White Overproof, Rum Fire)
- "pot_aged": Pot Still Aged / Long Aged (e.g. Hampden Estate 8, Worthy Park Single Estate Reserve)
- "column_lightly_aged": Column Still Lightly Aged (e.g. Bacardi Superior, Don Q Cristal, Flor de Cana 4)
- "black_pot": Black Pot Still (e.g. Hamilton Jamaican Pot Still Black)
- "cane_other": Other Cane / Cachaca / Clairin / Rhum Agricole outside Martinique AOC (e.g. Barbancourt, Leblon, Clairin)
- "flavored": Flavored or Spiced rum (e.g. Stiggins' Fancy Pineapple, Sailor Jerry, Bumbu)
- null: genuinely unknown or not enough information."""


def classify_with_haiku(ai_key, batch):
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "rum_sc_category": {
                            "anyOf": [{"type": "string", "enum": list(SC_CATEGORIES)}, {"type": "null"}]
                        },
                    },
                    "required": ["id", "rum_sc_category"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }
    lines = []
    for r in batch:
        facts = [
            f"producer={r.get('producer') or '?'}",
            f"country={r.get('country') or '?'}",
            f"age={r.get('age_years') if r.get('age_years') is not None else '?'}",
            f"abv={r.get('abv') if r.get('abv') is not None else '?'}",
        ]
        lines.append(f"- id={r['id']} | {r['canonical_name']} | " + ", ".join(facts))
    payload = {
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 4096,
        "system": SYSTEM_PROMPT,
        "tools": [{"name": "classify_rums", "description": "Record SC categories.", "input_schema": schema}],
        "tool_choice": {"type": "tool", "name": "classify_rums"},
        "messages": [{"role": "user", "content": "Classify each rum:\n" + "\n".join(lines)}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "x-api-key": ai_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for block in data.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == "classify_rums":
            out = {}
            for item in block.get("input", {}).get("items", []):
                cid = item.get("id")
                cat = item.get("rum_sc_category")
                out[cid] = cat if cat in SC_CATEGORIES else None
            return out
    return {}


def main():
    ap = argparse.ArgumentParser(description="Classify catalog rums by Smuggler's Cove category.")
    ap.add_argument("--apply", action="store_true", help="Write changes to Supabase (default: dry-run)")
    ap.add_argument("--all", action="store_true", help="Re-evaluate rums that already have a category")
    ap.add_argument("--ai", action="store_true", help="Also ask Haiku about rums the rules don't cover (paid)")
    ap.add_argument("--seed-only", action="store_true", help="Rules only (the default; kept for older notes)")
    ap.add_argument("--batch-size", type=int, default=30, help="Bottles per Haiku request")
    args = ap.parse_args()

    sb_url, sb_key, ai_key = load_creds()
    rums = fetch_rums(sb_url, sb_key, include_all=args.all)
    print(f"Loaded {len(rums)} catalog rum(s) to evaluate.")
    if not rums:
        return

    proposed = {}
    via = {}
    remaining = []
    for r in rums:
        hit = match_seed(r)
        if hit:
            proposed[r["id"]] = hit
            via[r["id"]] = "seed"
        else:
            remaining.append(r)

    print(f"Matched {len(proposed)} via deterministic seed rules; {len(remaining)} remaining.")

    if remaining and not args.ai:
        print(f"{len(remaining)} rum(s) left for the AI pass — add --ai to classify them (paid).")
    if remaining and args.ai:
        if not ai_key:
            print("Note: ANTHROPIC_API_KEY not set — skipping AI pass for remaining bottles.")
        else:
            for i in range(0, len(remaining), args.batch_size):
                chunk = remaining[i:i + args.batch_size]
                print(f"  Haiku batch {i // args.batch_size + 1} ({len(chunk)} bottles)...")
                res = classify_with_haiku(ai_key, chunk)
                for r in chunk:
                    cat = res.get(r["id"])
                    if cat:
                        proposed[r["id"]] = cat
                        via[r["id"]] = "haiku"

    batches_dir = os.path.join(SCRIPT_DIR, "batches")
    os.makedirs(batches_dir, exist_ok=True)
    csv_path = os.path.join(batches_dir, "rum_sc_review.csv")
    counts = collections.Counter()
    changes = []
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "canonical_name", "country", "age_years", "abv", "current", "proposed", "via"])
        for r in rums:
            prop = proposed.get(r["id"])
            counts[prop or "(unclassified)"] += 1
            w.writerow([
                r["id"], r["canonical_name"], r.get("country") or "",
                r.get("age_years") or "", r.get("abv") or "",
                r.get("rum_sc_category") or "", prop or "", via.get(r["id"], ""),
            ])
            if prop and prop != r.get("rum_sc_category"):
                changes.append((r["id"], r["canonical_name"], prop))

    print("\nCategory distribution:")
    for k, v in sorted(counts.items(), key=lambda kv: (kv[0] not in SC_CATEGORIES, kv[0])):
        label = SC_LABELS.get(k, k)
        print(f"  {label:<38} {v}")
    print(f"\nReview CSV written to: {csv_path}")
    print(f"Pending updates: {len(changes)}")

    if not args.apply:
        print("\nNothing saved — re-run with --apply to save to Supabase.")
        return

    updated = 0
    for pid, name, cat in changes:
        q = urllib.parse.quote(pid, safe="")
        sb_request(sb_url, sb_key, "PATCH", f"/rest/v1/spirit_products?id=eq.{q}", body={"rum_sc_category": cat})
        updated += 1
    if updated:
        sb_request(sb_url, sb_key, "POST", "/rest/v1/rpc/refresh_spirit_consensus", body={})
    print(f"Updated {updated} rum(s) and refreshed spirit_consensus.")


if __name__ == "__main__":
    main()
