#!/usr/bin/env python3
"""Classify bar recipes (`recipes` where section = 'bar') into the 6 root
families from Death & Co's Cocktail Codex.

Works on ONE person's recipes (--user-id, required): other members' recipes are
private, and they haven't asked for their cocktails to go to the AI. Each member
can classify their own in the app (Account -> Bar frameworks, then Classify).

Free by default: lists the cocktails that would be classified and how many AI
calls that takes, and stops. --ai runs the classification (paid) and shows the
proposed families without saving; --apply runs it and saves.

Usage:
  python3 scripts/classify_codex.py --user-id ID              # free: what would be sent
  python3 scripts/classify_codex.py --user-id ID --ai         # paid: proposed families
  python3 scripts/classify_codex.py --user-id ID --apply      # paid: classify and save
  python3 scripts/classify_codex.py --user-id ID --all --ai   # re-evaluate classified ones too

Python 3.9+, standard library only.
"""
import argparse
import collections
import json
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))

CODEX_FAMILIES = ("old-fashioned", "martini", "daiquiri", "sidecar", "highball", "flip")

SYSTEM_PROMPT = """You classify home-bar cocktail recipes into the 6 root cocktail families from Death & Co's Cocktail Codex. Call classify_cocktails once with one entry per recipe id.

Allowed codex_family values:
- "old-fashioned": spirit + sweetener + bitters/seasoning (Old-Fashioned, Sazerac, Mint Julep, Ti' Punch, Corn 'n' Oil)
- "martini": spirit + aromatized/fortified wine + optional bitters (Martini, Manhattan, Negroni, Boulevardier, Martinez, Vesper)
- "daiquiri": spirit + citrus + sugar/syrup (Daiquiri, Whiskey Sour, Gimlet, Tommy's Margarita, Jungle Bird, Caipirinha)
- "sidecar": spirit + citrus + sweet liqueur (Sidecar, Classic Margarita w/ Cointreau, Mai Tai, Last Word, Paper Plane, Cosmopolitan)
- "highball": spirit + carbonated/sparkling mixer (Highball, G&T, Dark 'n' Stormy, Mule, Paloma, Tom Collins, Mojito, French 75, Spritz)
- "flip": spirit + sweetener + whole egg, cream, or coconut cream emulsion (Flip, Eggnog, White Russian, Pina Colada, Painkiller, Espresso Martini)
- null: genuinely does not fit (e.g. a standalone syrup/infusion component)."""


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


def load_creds(need_ai=True):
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
    if need_ai and not ai_key:
        sys.exit("Missing ANTHROPIC_API_KEY (env or .env.local).")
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


def fetch_bar_recipes(base_url, key, include_all=False, user_id=None):
    rows = []
    offset = 0
    page = 1000
    filt = "" if include_all else "&codex_family=is.null"
    if user_id:
        filt += f"&user_id=eq.{urllib.parse.quote(user_id, safe='')}"
    while True:
        path = (
            "/rest/v1/recipes"
            "?select=id,user_id,name,ingredients,method,codex_family"
            f"&section=eq.bar{filt}&order=name.asc"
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


def classify_batch(ai_key, batch):
    schema = {
        "type": "object",
        "properties": {
            "classifications": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "codex_family": {
                            "anyOf": [{"type": "string", "enum": list(CODEX_FAMILIES)}, {"type": "null"}]
                        },
                    },
                    "required": ["id", "codex_family"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["classifications"],
        "additionalProperties": False,
    }
    lines = []
    for r in batch:
        ings = ", ".join(
            str(i.get("item") if isinstance(i, dict) else i).strip()
            for i in (r.get("ingredients") or [])[:16]
            if i
        )
        steps = " ".join(
            str(s.get("text") if isinstance(s, dict) else s).strip()
            for s in (r.get("method") or [])[:5]
            if s
        )[:180]
        lines.append(f"- id={r['id']} | {r['name']} | ingredients: {ings or 'none'}{' | method: ' + steps if steps else ''}")

    payload = {
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 4096,
        "system": SYSTEM_PROMPT,
        "tools": [{"name": "classify_cocktails", "description": "Return Codex families.", "input_schema": schema}],
        "tool_choice": {"type": "tool", "name": "classify_cocktails"},
        "messages": [{"role": "user", "content": "Classify each cocktail:\n" + "\n".join(lines)}],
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
        if block.get("type") == "tool_use" and block.get("name") == "classify_cocktails":
            out = {}
            for c in block.get("input", {}).get("classifications", []):
                fam = c.get("codex_family")
                out[c.get("id")] = fam if fam in CODEX_FAMILIES else None
            return out
    return {}


def main():
    ap = argparse.ArgumentParser(description="Classify bar cocktails into Cocktail Codex root families.")
    ap.add_argument("--user-id", required=True,
                    help="The one owner whose cocktails to classify (Authentication -> Users)")
    ap.add_argument("--ai", action="store_true", help="Run the classification (paid) and show proposals")
    ap.add_argument("--apply", action="store_true", help="Run the classification (paid) and save it")
    ap.add_argument("--all", action="store_true", help="Re-evaluate already classified recipes too")
    ap.add_argument("--batch-size", type=int, default=40, help="Cocktails per Haiku request")
    args = ap.parse_args()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", args.user_id):
        sys.exit("--user-id must be the account's UUID (Supabase -> Authentication -> Users).")

    sb_url, sb_key, ai_key = load_creds(need_ai=args.ai or args.apply)
    recipes = fetch_bar_recipes(sb_url, sb_key, include_all=args.all, user_id=args.user_id)
    print(f"Loaded {len(recipes)} bar recipe(s) to classify.")
    if not recipes:
        return
    calls = -(-len(recipes) // args.batch_size)
    if not (args.ai or args.apply):
        for r in recipes:
            print(f"  {r['name'][:60]}")
        print(f"\nFree preview: {len(recipes)} cocktail(s) would go to the AI in {calls} call(s).")
        print("Add --ai to see proposed families (paid), or --apply to classify and save.")
        return

    proposed = {}
    for i in range(0, len(recipes), args.batch_size):
        chunk = recipes[i:i + args.batch_size]
        proposed.update(classify_batch(ai_key, chunk))

    counts = collections.Counter()
    changes = []
    print(f"\n{'Recipe':<38} {'Current':<16} {'Proposed'}")
    print("-" * 74)
    for r in recipes:
        cur = r.get("codex_family")
        prop = proposed.get(r["id"])
        counts[prop or "(unclassified)"] += 1
        print(f"{r['name'][:37]:<38} {(cur or '-'):<16} {prop or '-'}")
        if prop != cur and prop is not None:
            changes.append((r["id"], prop))

    print("\nSummary:")
    for fam, n in sorted(counts.items()):
        print(f"  {fam:<18} {n}")
    print(f"Pending updates: {len(changes)}")

    if not args.apply:
        print("\nNothing saved — re-run with --apply to save to Supabase.")
        return

    for rid, fam in changes:
        q = urllib.parse.quote(rid, safe="")
        sb_request(sb_url, sb_key, "PATCH", f"/rest/v1/recipes?id=eq.{q}", body={"codex_family": fam})
    print(f"Updated {len(changes)} bar recipe(s).")


if __name__ == "__main__":
    main()
