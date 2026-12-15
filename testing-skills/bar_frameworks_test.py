#!/usr/bin/env python3
"""Bar frameworks (v2.4) behaviour test — no backend, no spend.

Boots the REAL index.html DOM + app.js against an in-memory Supabase that keeps
table state and logs every call, with Cocktail Codex turned on, then checks:
  - ✨ Classify saves one write per family (not one per cocktail), counts only
    rows actually saved, and remembers a drink it couldn't place so it isn't
    sent (and paid for) again
  - the in-app backup carries each cocktail's family
  - "Copy to my book" keeps a shared cocktail's family
  - saving a recipe still works before supabase/sql/bar-codex-sc.sql has run
  - a recipe tagged "syrup" gets a syrup filter chip, a box in the recipe
    form, and is never sent to ✨ Classify (it isn't a drink)
  - Bar & Pantry's rum-style menu shows the catalog's style, takes your own,
    and goes back to the catalog's
  - a rum recipe shows each rum's style: from a bottle in your bar, from the
    catalog for a brand, or from the recipe's own words; nothing for non-rum
  - bottle rows give the style its own column (a plain, readable number)
NOTE: runs UNSTYLED — no layout assertions (those live in viewport_smoke_test.py).
Run: python3 testing-skills/bar_frameworks_test.py
"""
import http.server, socketserver, subprocess, os, re, json, sys, threading, pathlib

def _find_repo():
    for d in [pathlib.Path.cwd(), *pathlib.Path(__file__).resolve().parents]:
        if (d / "index.html").exists() and (d / "app.js").exists():
            return d
    sys.exit("no repo root found")

REPO = _find_repo()
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
TEST_HTML = REPO / "test_bar_frameworks.html"

HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>RUNNING</title>
<script>
var SUPABASE_URL = "http://localhost/stub", SUPABASE_ANON_KEY = "stub";
function cocktail(id, owner, name, family) {
  return { id: id, user_id: owner, section: "bar", name: name, subtitle: null, source: null, tags: [],
    base_servings: 1, servings_label: "drinks", codex_family: family,
    ingredients: [{ amount: 2, unit: "oz", item: "rum", group: null }, { amount: 1, unit: "oz", item: "lime juice", group: null }],
    method: [{ text: "Shake with ice.", group: null }], specs: null, notes: null, is_favorite: false, created_at: "2026-01-01T00:00:00Z" };
}
var DB = {
  recipes: [
    { id: "k1", user_id: "u1", section: "kitchen", name: "Plain Soup", subtitle: null, source: null, tags: [], base_servings: 4,
      servings_label: "servings", codex_family: null, ingredients: [{ amount: 1, unit: "cup", item: "stock", group: null }],
      method: [{ text: "Heat.", group: null }], specs: null, notes: null, is_favorite: false, created_at: "2026-01-01T00:00:00Z" },
    cocktail("c1", "u1", "Daiquiri", null),
    cocktail("c2", "u1", "Gimlet", null),
    cocktail("c3", "u1", "Rich Simple Syrup", null),
    cocktail("c9", "u2", "Pat's Martini", "martini"),
    Object.assign(cocktail("c4", "u1", "Orgeat Syrup", null), { tags: ["syrup"] }),
    Object.assign(cocktail("c6", "u1", "Rum Test Punch", "highball"), { ingredients: [
      { amount: 2, unit: "oz", item: "white rum", group: null },
      { amount: 1, unit: "oz", item: "Smith & Cross", group: null },
      { amount: 1, unit: "oz", item: "Hampden Estate rum", group: null },
      { amount: 0.5, unit: "oz", item: "lime juice", group: null } ] }),
    Object.assign(cocktail("c7", "u1", "Don's Own Grog", "daiquiri"), { ingredients: [
      { amount: 1, unit: "oz", item: "blended aged rum (\u2462) \u2014 e.g., Appleton Signature, Doorly's 5", group: null },
      { amount: 0.5, unit: "oz", item: "blended lightly aged rum", group: null },
      { amount: 0.5, unit: "oz", item: "black blended rum (\u2464)", group: null },
      { amount: 0.5, unit: "oz", item: "black blended overproof rum", group: null },
      { amount: 0.5, unit: "oz", item: "lightly aged rum", group: null },
      { amount: 0.5, unit: "oz", item: "rum (SC 4)", group: null } ] })
  ],
  recipe_shares: [{ recipe_id: "c9", shared_with_user_id: "u1", shared_by_user_id: "u2", created_at: "2026-04-01T00:00:00Z" }],
  profiles: [{ id: "u1", display_name: "T", diet_prefs: null, grocery_prefs: null, kroger_prefs: null, bar_prefs: { cocktailCodex: true, smugglersCove: true } }],
  inventory_items: [{ id: "i1", user_id: "u1", section: "bar", category: "rum", name: "Smith & Cross", status: "in", product_id: "p1", rum_sc_category: null }],
  spirit_products: [{ id: "p1", canonical_name: "Smith & Cross", category: "rum", rum_sc_category: "1" },
                    { id: "p7", canonical_name: "Hampden Estate 8 Year Old", category: "rum", rum_sc_category: "pot_aged" }],
  spirit_consensus: [], meal_plan_entries: [], grocery_basket_items: [], grocery_manual_items: [], grocery_checked_items: []
};
var MIGRATED = true, CANDIDATE_CALLS = 0;           // false: the recipes table has no codex_family column yet
var CALLS = [], INVOKES = [], CLIPBOARD = [];
var CLASSIFY = { c1: "daiquiri", c2: "daiquiri", c3: null };
var KEYS = { recipe_shares: ["recipe_id", "shared_with_user_id"] };
function clone(x) { return JSON.parse(JSON.stringify(x)); }
function makeBuilder(table) {
  var st = { op: "select", rows: null, patch: null, filters: [], single: false, wantRows: false };
  function match(r) { return st.filters.every(function (f) { return f[0] === "eq" ? r[f[1]] === f[2] : f[2].indexOf(r[f[1]]) >= 0; }); }
  function exec() {
    var rows = DB[table] || (DB[table] = []);
    CALLS.push({ table: table, op: st.op, rows: clone(st.rows), patch: clone(st.patch), filters: clone(st.filters) });
    var payload = st.op === "update" ? st.patch : st.rows;
    var named = payload && JSON.stringify(payload).indexOf('"codex_family"') >= 0;
    if (!MIGRATED && table === "recipes" && named)
      return { data: null, error: { message: "Could not find the 'codex_family' column of 'recipes' in the schema cache", code: "PGRST204" } };
    if (st.op === "insert" || st.op === "upsert") {
      var list = Array.isArray(st.rows) ? st.rows : [st.rows];
      var keys = KEYS[table] || ["id"];
      list.forEach(function (r0) {
        var r = Object.assign({}, r0);
        if (!r.id && keys[0] === "id") r.id = table + "-" + Math.random().toString(36).slice(2, 7);
        var i = rows.findIndex(function (x) { return keys.every(function (k) { return x[k] === r[k]; }); });
        if (i >= 0) rows[i] = Object.assign(rows[i], r); else rows.push(r);
      });
      return { data: st.single ? list[0] : list, error: null };
    }
    if (st.op === "update") {
      var hit = rows.filter(match).filter(function (r) { return table !== "recipes" || r.user_id === "u1"; });  // RLS: your own
      hit.forEach(function (r) { Object.assign(r, st.patch); });
      return { data: st.wantRows ? clone(hit) : null, error: null };
    }
    if (st.op === "delete") { DB[table] = rows.filter(function (r) { return !match(r); }); return { data: null, error: null }; }
    var out = clone(rows.filter(match));
    return { data: st.single ? (out[0] || null) : out, error: null };
  }
  var p = new Proxy({}, { get: function (t, k) {
    if (k === "then") return function (f, r) { return Promise.resolve(exec()).then(f, r); };
    if (k === "catch") return function (r) { return Promise.resolve(exec()).catch(r); };
    return function () {
      var a = arguments;
      if (k === "insert" || k === "upsert") { st.op = k; st.rows = a[0]; }
      else if (k === "delete") st.op = "delete";
      else if (k === "update") { st.op = "update"; st.patch = a[0]; }
      else if (k === "select" && st.op !== "select") st.wantRows = true;
      else if (k === "eq") st.filters.push(["eq", a[0], a[1]]);
      else if (k === "in") st.filters.push(["in", a[0], a[1]]);
      else if (k === "single" || k === "maybeSingle") st.single = true;
      return p;
    };
  }});
  return p;
}
window.supabase = { createClient: function () { return {
  from: function (t) { return makeBuilder(t); },
  rpc: function (fn, args) {
    if (fn === "my_people") return Promise.resolve({ data: [{ id: "u1", display_name: "T" }, { id: "u2", display_name: "Pat" }], error: null });
    if (fn === "is_approved_member") return Promise.resolve({ data: true, error: null });
    if (fn === "spirit_candidates") { CANDIDATE_CALLS++;
      return Promise.resolve({ data: DB.spirit_products.filter(function (p) { return /hampden/.test(args && args.q || "") && /hampden/i.test(p.canonical_name); }).map(function (p) {
        return { product_id: p.id, canonical_name: p.canonical_name, category: p.category, score: 0.6 }; }), error: null }); }
    return Promise.resolve({ data: [], error: null });
  },
  auth: {
    onAuthStateChange: function (cb) { setTimeout(function () { cb("INITIAL_SESSION", { user: { id: "u1", email: "t@t.co" } }); }, 0); return { data: { subscription: { unsubscribe: function () {} } } }; },
    signOut: function () { return Promise.resolve({ error: null }); }
  },
  functions: { invoke: function (name, opts) {
    INVOKES.push({ name: name, body: clone(opts && opts.body) });
    if (name === "generate-recipe" && opts.body.mode === "classify-codex")
      return Promise.resolve({ data: { classifications: opts.body.recipes.map(function (r) { return { id: r.id, codex_family: CLASSIFY[r.id] === undefined ? null : CLASSIFY[r.id] }; }) }, error: null });
    return Promise.resolve({ data: {}, error: null });
  } }
}; } };
</script></head>
<body>
<pre id="smoke-results" style="display:none"></pre>
<script>
var RESULTS = [], JS_ERRORS = [];
window.confirm = function () { return true; };
Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: function (t) { CLIPBOARD.push(t); return Promise.resolve(); } } });
window.addEventListener("error", function (e) { JS_ERRORS.push(String(e.message)); });
window.addEventListener("unhandledrejection", function (e) { JS_ERRORS.push("rejection: " + String(e.reason && e.reason.message || e.reason)); });
function assert(n, c, d) { RESULTS.push({ name: n, pass: !!c, detail: String(d == null ? "" : d) }); }
function finish() { document.getElementById("smoke-results").textContent = JSON.stringify(RESULTS);
  document.title = "TESTDONE " + RESULTS.filter(function (r) { return r.pass; }).length + "/" + RESULTS.length; }
function click(el) { if (el) el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, view: window })); }
function delay(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function $(s) { return document.querySelector(s); }
function txt(el) { return el ? el.textContent.replace(/\s+/g, " ").trim() : ""; }
async function until(fn, ms) { var w = 0; while (!fn() && w < (ms || 4000)) { await delay(50); w += 50; } return fn(); }
function calls(table, op) { return CALLS.filter(function (c) { return c.table === table && c.op === op; }); }
function rec(id) { return DB.recipes.filter(function (r) { return r.id === id; })[0]; }
async function openMenu(id, menuSel) {
  var row = document.querySelector('.item[data-id="' + id + '"]');
  if (!row.querySelector(".detail-more-btn")) click(row.querySelector(".item-head"));
  await until(function () { return !!document.querySelector('.item[data-id="' + id + '"] .detail-more-btn'); });
  click(document.querySelector('.item[data-id="' + id + '"] .detail-more-btn'));
  await until(function () { return !!$(menuSel); });
  click($(menuSel));
}

async function runTests() {
  try {
    click($(".tab-bar"));
    await until(function () { return !!$("#codex-classify-all"); });
    // ---------- syrup filter ----------
    assert("the recipe form offers a syrup tag", !!document.querySelector('input[name="rf-tag"][value="syrup"]'), "");
    var syrupChip = Array.prototype.slice.call(document.querySelectorAll("#filter-tag-cloud [data-tag]")).filter(function (b) { return b.dataset.tag === "syrup"; })[0];
    assert("the filter sheet has a syrup chip", syrupChip && /syrup · 1/.test(txt(syrupChip)), txt($("#filter-tag-cloud")));
    click(syrupChip); await delay(150);
    var shown = Array.prototype.slice.call(document.querySelectorAll("#item-list .item")).map(function (li) { return li.dataset.id; });
    assert("…which shows just the syrup", shown.join() === "c4", shown.join());
    click($("#clear-tags")); await delay(150);

    // ---------- Codex chips: only families that have cocktails ----------
    var chips = Array.prototype.slice.call(document.querySelectorAll("#codex-bar [data-codex-filter]")).map(txt);
    assert("no Codex chip shows an empty family", !chips.some(function (c) { return / 0$/.test(c); }), chips.join(" | "));
    assert("…but the families in use are there", chips.some(function (c) { return /^Highball/.test(c); }), chips.join(" | "));

    // ---------- classify ----------
    assert("Classify offers the three unclassified cocktails", /Classify 3/.test(txt($("#codex-classify-all"))), txt($("#codex-bar")));
    click($("#codex-classify-all"));
    await until(function () { return INVOKES.length && !$("#codex-classify-all"); }, 3000);
    await delay(300);
    var sent = (INVOKES[0] && INVOKES[0].body.recipes || []).map(function (r) { return r.id; }).sort();
    assert("one classify request with your three cocktails — never the syrup", INVOKES.length === 1 && sent.join() === "c1,c2,c3", JSON.stringify(sent));
    var ups = calls("recipes", "update");
    assert("two cocktails in one family are saved in ONE write", ups.length === 1, JSON.stringify(ups));
    assert("…filtered to exactly those two", ups[0] && ups[0].filters.some(function (f) { return f[0] === "in" && f[2].slice().sort().join() === "c1,c2"; }), JSON.stringify(ups[0] && ups[0].filters));
    assert("both are saved as Daiquiri", rec("c1").codex_family === "daiquiri" && rec("c2").codex_family === "daiquiri", "");
    assert("the syrup stays unclassified", rec("c3").codex_family === null, rec("c3").codex_family);
    var toastText = txt($(".toast"));
    assert("the toast counts what was saved and what didn't fit", /Classified 2 cocktails/.test(toastText) && /1 didn.t fit/.test(toastText), toastText);
    assert("the drink that didn't fit is remembered on this device", JSON.parse(localStorage.getItem("hi:u1:codexUnplaceable") || "[]").indexOf("c3") >= 0, localStorage.getItem("hi:u1:codexUnplaceable"));
    assert("…so the Classify button doesn't come back for it", !$("#codex-classify-all"), txt($("#codex-bar")));

    // ---------- backup export ----------
    click($("#copy-backup")); await until(function () { return CLIPBOARD.length > 0; });
    var exp = JSON.parse(CLIPBOARD[0] || "{}").recipes || [];
    var byName = {}; exp.forEach(function (r) { byName[r.name] = r; });
    assert("the backup keeps a cocktail's family", byName["Daiquiri"] && byName["Daiquiri"].codex_family === "daiquiri", JSON.stringify(byName["Daiquiri"]));
    assert("…and a kitchen recipe has none", byName["Plain Soup"] && byName["Plain Soup"].codex_family === null, JSON.stringify(byName["Plain Soup"]));
    assert("shared recipes stay out of your backup", !byName["Pat's Martini"], "");

    // ---------- copy a shared cocktail ----------
    click($("#toggle-shared"));
    await until(function () { return !!document.querySelector('.item[data-id="c9"]'); });
    await openMenu("c9", ".copy-to-book-btn");
    await until(function () { return calls("recipes", "insert").length > 0; });
    var ins = calls("recipes", "insert")[0];
    assert("Copy to my book keeps the cocktail's family", ins && ins.rows && ins.rows.codex_family === "martini", JSON.stringify(ins && ins.rows));
    await delay(300);
    click($("#toggle-shared"));
    await until(function () { return !!document.querySelector('.item[data-id="c1"]'); });

    // ---------- saving before the migration ----------
    MIGRATED = false; CALLS.length = 0;
    await openMenu("c1", ".edit-recipe");
    await until(function () { return !$("#recipe-form-panel") || !$("#recipe-form-panel").hidden; });
    await delay(200);
    $("#recipe-form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await until(function () { return calls("recipes", "update").length >= 2; }, 3000);
    await delay(300);
    var tries = calls("recipes", "update");
    assert("before the migration, a save is retried without the new column", tries.length === 2 &&
      "codex_family" in tries[0].patch && !("codex_family" in tries[1].patch), JSON.stringify(tries.map(function (t) { return Object.keys(t.patch); })));
    assert("…and goes through", /Recipe updated/.test(txt($(".toast"))) && $("#recipe-form-panel").hidden, txt($(".toast")) + " | form hidden=" + $("#recipe-form-panel").hidden);
    MIGRATED = true;

    // ---------- rum style menu in Bar & Pantry ----------
    click($("#open-inventory"));
    await until(function () { return !!$('[data-inv-sc="i1"]'); });
    var sel = $('[data-inv-sc="i1"]');
    assert("the menu names the catalog's style", sel && /Catalog style: 1 · Pot Light/.test(sel.options[0].text), sel && sel.options[0].text);
    assert("…and starts on it (no style of your own)", sel && sel.value === "", sel && sel.value);
    CALLS.length = 0;
    sel.value = "3"; sel.dispatchEvent(new Event("change", { bubbles: true })); await delay(200);
    var inv = DB.inventory_items[0];
    assert("picking a style saves it as your own", inv.rum_sc_category === "3" && calls("inventory_items", "update").length === 1, JSON.stringify(inv));
    sel = $('[data-inv-sc="i1"]');
    sel.value = ""; sel.dispatchEvent(new Event("change", { bubbles: true })); await delay(200);
    assert("picking the catalog option goes back to the catalog's", DB.inventory_items[0].rum_sc_category === null && calls("inventory_items", "update").length === 2, JSON.stringify(DB.inventory_items[0]));

    // ---------- rum styles in a recipe ----------
    click($("#close-inventory")); await delay(100);
    var head = document.querySelector('.item[data-id="c6"] .item-head');
    click(head);
    await until(function () { return document.querySelectorAll('.item[data-id="c6"] .ing-sc').length >= 3; }, 3000);
    var lis = Array.prototype.slice.call(document.querySelectorAll('.item[data-id="c6"] .ing-list li'));
    function badgeOf(re) { var li = lis.filter(function (x) { return re.test(txt(x)); })[0]; var b = li && li.querySelector(".ing-sc .sc-badge"); return b ? txt(b) + "|" + txt(li.querySelector(".ing-sc-name")) + "|" + b.getAttribute("title") : ""; }
    lis = Array.prototype.slice.call(document.querySelectorAll('.item[data-id="c6"] .ing-list li'));
    assert("the + button steps aside while a recipe is open", $("#add-fab").classList.contains("is-tucked"), $("#add-fab").className);
    assert("“white rum” reads as 2 · Blend Light, from the wording", /^2\|Blend Light\|.*wording/.test(badgeOf(/white rum/)), badgeOf(/white rum/));
    assert("“Smith & Cross” uses the style of your own bottle", /^1\|Pot Light\|.*your Smith & Cross/.test(badgeOf(/Smith/)), badgeOf(/Smith/));
    assert("“Hampden Estate rum” is found in the catalog", /^PA\|Pot Aged\|.*Hampden Estate 8/.test(badgeOf(/Hampden/)), badgeOf(/Hampden/));
    assert("…with one catalog lookup", CANDIDATE_CALLS === 1, CANDIDATE_CALLS);
    assert("lime juice gets no style", !lis.filter(function (x) { return /lime juice/.test(txt(x)); })[0].querySelector(".ing-sc"), "");
    // A category the recipe states wins, and "lightly" is never read as "aged".
    var calls0 = CANDIDATE_CALLS;
    click(document.querySelector('.item[data-id="c7"] .item-head'));
    await until(function () { return document.querySelectorAll('.item[data-id="c7"] .ing-sc').length >= 6; }, 3000);
    lis = Array.prototype.slice.call(document.querySelectorAll('.item[data-id="c7"] .ing-list li'));
    assert("“blended aged rum (③)” reads as 3, the stated category", /^3\|Blend Aged\|.*category the recipe names/.test(badgeOf(/Appleton/)), badgeOf(/Appleton/));
    assert("“blended lightly aged rum” reads as 2, not 3", /^2\|Blend Light\|/.test(badgeOf(/blended lightly aged/)), badgeOf(/blended lightly aged/));
    assert("“black blended rum (⑤)” reads as 5", /^5\|Black\|/.test(badgeOf(/black blended rum/)), badgeOf(/black blended rum/));
    assert("“black blended overproof rum” reads as 6, not 5", /^6\|/.test(badgeOf(/overproof/)), badgeOf(/overproof/));
    assert("a plain “lightly aged rum” reads as 2", /^2\|.*wording/.test(badgeOf(/^(?!.*blended).*lightly aged/)), badgeOf(/^(?!.*blended).*lightly aged/));
    assert("“rum (SC 4)” reads as 4", /^4\|/.test(badgeOf(/SC 4/)), badgeOf(/SC 4/));
    assert("a stated category needs no catalog lookup", CANDIDATE_CALLS === calls0, CANDIDATE_CALLS + " vs " + calls0);

    $("#pref-sc").checked = false; $("#pref-sc").dispatchEvent(new Event("change", { bubbles: true })); await delay(200);
    assert("turning Smuggler's Cove off hides them", !document.querySelector('.item[data-id="c6"] .ing-sc'), "");
    $("#pref-sc").checked = true; $("#pref-sc").dispatchEvent(new Event("change", { bubbles: true })); await delay(200);
    for (var k = 0; k < 10 && document.querySelector(".item.is-open"); k++) {   // each close redraws its row: re-query
      click(document.querySelector(".item.is-open .item-head")); await delay(120);
    }
    assert("…and comes back once every recipe is closed", !document.querySelector(".item.is-open") && !$("#add-fab").classList.contains("is-tucked"),
      document.querySelectorAll(".item.is-open").length + " open, " + $("#add-fab").className);
  } catch (e) {
    assert("no exception", false, String(e && e.stack || e));
  }
  assert("no uncaught JS errors", JS_ERRORS.length === 0, JS_ERRORS.join(" | ").slice(0, 400));
  finish();
}

fetch("index.html").then(function (r) { return r.text(); }).then(function (t) {
  var doc = new DOMParser().parseFromString(t, "text/html");
  var frag = document.createDocumentFragment();
  Array.prototype.slice.call(doc.body.childNodes).forEach(function (n) {
    if (n.tagName === "SCRIPT") return;
    frag.appendChild(document.importNode(n, true));
  });
  document.body.appendChild(frag);
  var s = document.createElement("script"); s.src = "app.js";
  s.onload = function () {
    var tries = 0;
    (function wait() {
      if (document.querySelector('.item[data-id="k1"]') || tries > 80) { setTimeout(runTests, 200); return; }
      tries++; setTimeout(wait, 50);
    })();
  };
  s.onerror = function () { assert("app.js loaded", false, "load error"); finish(); };
  document.head.appendChild(s);
}).catch(function (e) { assert("boot", false, String(e)); finish(); });
</script>
</body></html>"""

def main():
    keep = "--keep" in sys.argv
    TEST_HTML.write_text(HTML); os.chdir(REPO)
    socketserver.TCPServer.allow_reuse_address = True
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a): pass
    httpd = socketserver.TCPServer(("127.0.0.1", 0), Quiet)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        out = ""
        for attempt in (1, 2):   # a busy machine can run out Chrome's virtual clock: one retry
            out = subprocess.run(
                [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
                 "--virtual-time-budget=60000", "--dump-dom",
                 f"http://127.0.0.1:{port}/{TEST_HTML.name}"],
                capture_output=True, text=True, timeout=150).stdout
            m = re.search(r'<pre id="smoke-results"[^>]*>(.*?)</pre>', out, re.S)
            if m and m.group(1).strip():
                break
    finally:
        httpd.shutdown()
        if TEST_HTML.exists() and not keep: TEST_HTML.unlink()
    m = re.search(r'<pre id="smoke-results"[^>]*>(.*?)</pre>', out, re.S)
    if not m or not m.group(1).strip():
        print("NO RESULTS:\n", out[:1800]); sys.exit(1)
    raw = m.group(1).replace("&quot;", '"').replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    res = json.loads(raw)
    for r in res:
        print(("  ok   " if r["pass"] else "FAIL  ") + r["name"] + ("" if r["pass"] else "  >> " + r["detail"]))
    print(f"\n{sum(1 for r in res if r['pass'])}/{len(res)} passed")
    sys.exit(0 if all(r["pass"] for r in res) else 2)

if __name__ == "__main__":
    main()
