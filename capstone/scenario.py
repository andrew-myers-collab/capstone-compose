"""Scripted scenario: drive the four tools and check every hand-off (steps S1 to S9)."""
import csv
import glob
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

from capstone.receiver import BAD_SKU, FLAKY_KEYS, find_event

# Tool commands and file formats. These follow the spec; confirm them against
# the README of each tool in vendor/ (the README wins over this file).
STOCK_HEADER = "sku,warehouse,lot,qty,uom,as_of"
ERP_STOCK_HEADER = "item,warehouse,lot,qty,uom,as_of"
WMS_ADJ_HEADER = "adj_id,sku,warehouse,lot,qty_delta,uom,reason,posted_at,ref"
ERP_ADJ_HEADER = "txn_id,item,warehouse,lot,qty_delta,uom,reason_code,posted_at,ref"
UOM_HEADER = "item,uom,base_per_uom"
QET = ["node", "bin/qet.js"]
WMS_AS_OF = "2026-03-02T06:00:00Z"
ERP_AS_OF = "2026-03-02T15:00:00Z"
EDI_RULES = ("SEG002", "QTY001", "QTY002", "ENV005")
GOOD_COUNT = 19


# ---------- pure helpers (unit tested) ----------

def build_events(n=20):
    """Return n synthetic events; the last one uses the bad sku."""
    rng = random.Random(42)
    events = []
    for i in range(1, n + 1):
        sku = "DEMO-100%d" % rng.randint(1, 5)
        warehouse = rng.choice(["W1", "W2"])
        lot = rng.choice(["L01", "L02"])
        qty = rng.randint(1, 20)
        if i == n:
            sku = BAD_SKU
        events.append({
            "key": "CAP-%04d" % i,
            "event": {"event_type": "shipment.created", "sku": sku,
                      "warehouse": warehouse, "lot": lot, "qty": qty},
        })
    return events


def stock_from_events(events, as_of):
    """Sum qty by (sku, warehouse, lot). Accept wrapped or plain event dicts."""
    totals = {}
    for item in events:
        ev = find_event(item) or {}
        if not ev:
            continue
        k = (ev["sku"], ev["warehouse"], ev["lot"])
        totals[k] = totals.get(k, 0) + int(ev["qty"])
    return [{"sku": s, "warehouse": w, "lot": l, "qty": q, "uom": "EA", "as_of": as_of}
            for (s, w, l), q in sorted(totals.items())]


def plant_erp_defects(rows):
    """Lower the first lot with qty > 7 by 7 and drop the last row (a WMS-only key)."""
    rows = [dict(r) for r in sorted(rows, key=lambda r: (r["sku"], r["warehouse"], r["lot"]))]
    short = next(i for i, r in enumerate(rows) if r["qty"] > 7)
    drop = len(rows) - 1 if short != len(rows) - 1 else len(rows) - 2
    rows[short]["qty"] -= 7
    del rows[drop]
    return rows


def to_erp_rows(rows):
    """Rename sku to item: the ERP stock file uses the item column."""
    return [{("item" if k == "sku" else k): v for k, v in r.items()} for r in rows]


def _as_list(data, names):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for name in names:
            if isinstance(data.get(name), list):
                return data[name]
    return None


def check_pending_empty(data):
    items = _as_list(data, ("events", "items", "jobs", "pending"))
    if items is None:
        return False, "unexpected pending payload"
    return len(items) == 0, "%d pending" % len(items)


def _key_of(item):
    if not isinstance(item, dict):
        return None
    for name in ("key", "idempotency_key", "idempotencyKey", "IdempotencyKey"):
        if name in item:
            return item[name]
    return None


def check_dead(data, expected="CAP-0020"):
    items = _as_list(data, ("jobs", "dead", "events", "items"))
    if items is None:
        return False, "unexpected dead payload"
    keys = [_key_of(i) for i in items]
    ok = len(items) == 1 and keys[0] == expected
    return ok, "dead=%d keys=%s" % (len(items), keys)


def check_retry(lines, keys=FLAKY_KEYS):
    bad = []
    for key in sorted(keys):
        mine = [l for l in lines if l.get("key") == key]
        if not mine or max(l["attempt"] for l in mine) < 2 or mine[-1]["status"] != 200:
            bad.append(key)
    return not bad, "retried ok" if not bad else "not proven: %s" % bad


def check_exactly_once(lines, keys):
    bad = []
    for key in keys:
        n = sum(1 for l in lines if l.get("key") == key and l.get("status") == 200)
        if n != 1:
            bad.append("%s=%d" % (key, n))
    return not bad, "%d keys once" % len(keys) if not bad else "wrong 200 counts: %s" % bad


def check_findings(data):
    """One REC001, one UNEXPLAINED REC003, no other high or medium finding."""
    items = [f for f in (_as_list(data, ("findings", "items", "results")) or []) if isinstance(f, dict)]
    lower = lambda f: {str(k).lower(): v for k, v in f.items()}
    rule = lambda f: next((lower(f)[k] for k in ("rule_id", "rule", "code", "ruleid", "id")
                           if k in lower(f)), None)
    status = lambda f: str(next((lower(f)[k] for k in ("status", "classification", "state")
                                 if k in lower(f)), "")).upper()
    severity = lambda f: str(next((lower(f)[k] for k in ("severity", "level", "priority")
                                   if k in lower(f)), "")).lower()
    rec001 = [f for f in items if rule(f) == "REC001"]
    rec003 = [f for f in items if rule(f) == "REC003" and status(f) == "UNEXPLAINED"]
    others = [f for f in items if f not in rec001 and f not in rec003
              and severity(f) in ("high", "medium")]
    ok = len(rec001) == 1 and len(rec003) == 1 and not others
    return ok, "REC001=%d REC003_UNEXPLAINED=%d other_high_medium=%d" % (len(rec001), len(rec003), len(others))


def summarize(steps):
    passed = sum(1 for s in steps if s["ok"])
    return {"steps": steps,
            "counts": {"steps": len(steps), "passed": passed, "failed": len(steps) - passed},
            "passed": passed == len(steps)}


def write_csv(path, header, rows):
    cols = header.split(",")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


# ---------- I/O and steps ----------

class Ctx:
    def __init__(self):
        self.relay = os.environ.get("RELAY_URL", "http://relay:8080").rstrip("/")
        self.receiver = os.environ.get("RECEIVER_URL", "http://receiver:9001").rstrip("/")
        self.out = os.environ.get("OUT_DIR", "/out")
        self.vendor = os.environ.get("VENDOR_DIR", "/vendor")
        self.events = build_events(20)
        self.notes = {}


def http(method, url, body=None, headers=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()


def get_json(url):
    status, raw = http("GET", url)
    return status, json.loads(raw or b"null")


def wait_ready(urls, limit=60):
    """Any HTTP answer counts as reachable."""
    end = time.time() + limit
    pending = list(urls)
    while pending and time.time() < end:
        try:
            http("GET", pending[0], timeout=3)
            pending.pop(0)
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    return not pending


def run(cmd, cwd, env_extra=None):
    env = dict(os.environ, **(env_extra or {}))
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


def read_log(ctx):
    path = os.path.join(ctx.out, "received.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def s1_edi(ctx):
    repo = os.path.join(ctx.vendor, "x12-edi-validator")
    env = {"PYTHONPATH": os.pathsep.join([repo, os.path.join(repo, "src")])}
    good = sorted(glob.glob(os.path.join(repo, "samples", "good", "*.edi"))) or \
        sorted(glob.glob(os.path.join(repo, "samples", "*.edi")))
    bad = os.path.join(repo, "samples", "bad", "945_bad.edi")
    ctx.notes["edi_bad"] = bad
    if not good:
        return False, "no good sample found"
    g_rc, _, g_err = run([sys.executable, "-m", "x12val", good[0], "--format", "json"], repo, env)
    b_rc, b_out, b_err = run([sys.executable, "-m", "x12val", bad, "--format", "json"], repo, env)
    try:
        found = set(_strings(json.loads(b_out))) & set(EDI_RULES)
    except ValueError:
        found = set()
    ok = g_rc == 0 and b_rc == 1 and found == set(EDI_RULES)
    return ok, "good rc=%d bad rc=%d rules=%s %s" % (g_rc, b_rc, sorted(found), (g_err + b_err).strip()[:200])


def s2_ingest(ctx):
    codes = []
    for e in ctx.events:
        status, _ = http("POST", ctx.relay + "/events", e["event"], {"Idempotency-Key": e["key"]})
        codes.append(status)
    first = ctx.events[0]
    status, raw = http("POST", ctx.relay + "/events", first["event"], {"Idempotency-Key": first["key"]})
    try:
        dup = json.loads(raw).get("duplicate") is True
    except (ValueError, AttributeError):
        dup = False
    ok = all(c == 202 for c in codes) and status == 200 and dup
    return ok, "first20=%s repeat=%d duplicate=%s" % (sorted(set(codes)), status, dup)


def s3_delivery(ctx):
    end = time.time() + 45
    detail = "no answer"
    while time.time() < end:
        try:
            _, data = get_json(ctx.relay + "/admin/events?state=pending")
            ok, detail = check_pending_empty(data)
            if ok:
                return True, detail
        except (urllib.error.URLError, OSError, ValueError) as e:
            detail = str(e)
        time.sleep(0.5)
    return False, "not empty after 45 s: " + detail


def s4_retry(ctx):
    return check_retry(read_log(ctx))


def s5_dead(ctx):
    try:
        _, data = get_json(ctx.relay + "/dead")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, str(e)
    return check_dead(data)


def s6_once(ctx):
    keys = [e["key"] for e in ctx.events if e["event"]["sku"] != BAD_SKU]
    return check_exactly_once(read_log(ctx), keys)


def s7_reconcile(ctx):
    repo = os.path.join(ctx.vendor, "inventory-reconciler")
    work = os.path.join(ctx.out, "reconcile")
    os.makedirs(work, exist_ok=True)
    good = [e["event"] for e in ctx.events if e["event"]["sku"] != BAD_SKU]
    seen, erp_events = set(), []
    for line in read_log(ctx):
        if line.get("status") == 200 and line.get("key") not in seen:
            seen.add(line["key"])
            erp_events.append(line.get("body"))
    wms = stock_from_events(good, WMS_AS_OF)
    erp = to_erp_rows(plant_erp_defects(stock_from_events(erp_events, ERP_AS_OF)))
    paths = {n: os.path.join(work, n) for n in
             ("wms_stock.csv", "erp_stock.csv", "wms_adj.csv", "erp_adj.csv", "uom_factors.csv")}
    write_csv(paths["wms_stock.csv"], STOCK_HEADER, wms)
    write_csv(paths["erp_stock.csv"], ERP_STOCK_HEADER, erp)
    write_csv(paths["wms_adj.csv"], WMS_ADJ_HEADER, [])
    write_csv(paths["erp_adj.csv"], ERP_ADJ_HEADER, [])
    skus = sorted({r["sku"] for r in wms})
    write_csv(paths["uom_factors.csv"], UOM_HEADER, [{"item": s, "uom": "EA", "base_per_uom": 1} for s in skus])
    env = {"PYTHONPATH": os.pathsep.join([repo, os.path.join(repo, "src")])}
    rc, out, err = run([sys.executable, "-m", "inventory_reconciler", "reconcile",
                        "--wms-stock", paths["wms_stock.csv"], "--erp-stock", paths["erp_stock.csv"],
                        "--wms-adj", paths["wms_adj.csv"], "--erp-adj", paths["erp_adj.csv"],
                        "--uom", paths["uom_factors.csv"], "--out", work], repo, env)
    raw = ""
    try:
        with open(os.path.join(work, "findings.json"), encoding="utf-8") as f:
            raw = f.read()
        ok, detail = check_findings(json.loads(raw))
    except (OSError, ValueError) as e:
        ok, detail = False, "no findings.json: %s" % e
    ok = ok and rc == 1
    if not ok:  # show the raw tool output in the CI log
        detail += " | stdout=%s | stderr=%s | findings.json=%s" % (
            out.strip()[:400], err.strip()[:400], raw.strip()[:1500])
    return ok, "rc=%d %s" % (rc, detail)


def qet(ctx, *args):
    repo = os.path.join(ctx.vendor, "quality-event-tracker")
    store = os.path.join(ctx.out, "qet-store.json")
    return run(QET + list(args) + ["--store", store], repo)


def nc_ids(text):
    """Unique NC ids in the text, in first-seen order."""
    return list(dict.fromkeys(re.findall(r"\bNC-\d+\b", text)))


def overdue_nc(text):
    """NC ids on lines that say OVERDUE (text) or in records marked OVERDUE (JSON)."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if data is not None:
        ids = []
        def walk(o):
            if isinstance(o, dict):
                if any(str(v).upper() == "OVERDUE" for v in o.values()):
                    ids.extend(nc_ids(" ".join(str(v) for v in o.values() if isinstance(v, str))))
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(data)
        return list(dict.fromkeys(ids))
    # Text: count NC lines under the "OVERDUE (n)" heading; a non-indented line starts a new section.
    section = []
    inside = False
    for line in text.splitlines():
        if line.strip() and not line[0].isspace():
            inside = line.strip().upper().startswith("OVERDUE")
        elif inside:
            section.append(line)
    return nc_ids("\n".join(section))


def s8_quality(ctx):
    store = os.path.join(ctx.out, "qet-store.json")
    if os.path.exists(store):
        os.remove(store)
    log = []
    rc, out, err = qet(ctx, "init")  # some versions need init; a failure here is only noted
    log.append("init rc=%d %s" % (rc, (out + err).strip()[:200]))
    titles = ["EDI 945 rejected: " + os.path.basename(ctx.notes.get("edi_bad", "945_bad.edi")),
              "Dead letter event CAP-0020 (DEMO-BAD-SKU)",
              "Unexplained stock drift of 7 units"]
    ids, errors = [], []
    for title in titles:
        rc, out, err = qet(ctx, "new", "NC", "--title", title, "--owner", "Ops Lead", "--today", "2026-03-02")
        found = nc_ids(out + err)
        log.append("new rc=%d %s" % (rc, (out + err).strip()[:200]))
        if rc != 0 or not found:
            errors.append("new failed")
            continue
        ids.append(found[0])
        rc, out, err = qet(ctx, "move", found[0], "REVIEW", "--note", "capstone scenario", "--today", "2026-03-02")
        log.append("move %s rc=%d %s" % (found[0], rc, (out + err).strip()[:200]))
        if rc != 0:
            errors.append("move %s failed" % found[0])
    c_rc, out, err = qet(ctx, "check", "--today", "2026-03-02")
    log.append("check rc=%d %s" % (c_rc, (out + err).strip()[:400]))
    try:
        with open(store, encoding="utf-8") as f:
            nc = nc_ids(f.read())
    except OSError:
        nc = []
    ok = len(nc) == 3 and c_rc == 0 and not errors
    detail = "nc=%d ids=%s check rc=%d" % (len(nc), ids, c_rc)
    if not ok:
        detail += " | " + " | ".join(log)
    return ok, detail


def s9_overdue(ctx):
    rc, out, err = qet(ctx, "overdue", "--today", "2026-05-01")
    ids = overdue_nc(out)
    ok = rc == 1 and len(ids) == 3
    detail = "rc=%d overdue_nc=%s" % (rc, ids)
    if not ok:
        detail += " | stdout=%s | stderr=%s" % (out.strip()[:1500], err.strip()[:400])
    return ok, detail



STEPS = [
    ("S1", "EDI gate", s1_edi),
    ("S2", "Ingest", s2_ingest),
    ("S3", "Delivery", s3_delivery),
    ("S4", "Retry proof", s4_retry),
    ("S5", "Dead letter", s5_dead),
    ("S6", "Exactly-once at receiver", s6_once),
    ("S7", "Reconcile", s7_reconcile),
    ("S8", "Quality records", s8_quality),
    ("S9", "Overdue", s9_overdue),
]


def main():
    ctx = Ctx()
    os.makedirs(ctx.out, exist_ok=True)
    if not wait_ready([ctx.relay + "/healthz", ctx.receiver + "/healthz"]):
        print("scenario: a service was not reachable within 60 s", file=sys.stderr)
        return 2
    steps = []
    for sid, name, fn in STEPS:
        try:
            ok, detail = fn(ctx)
        except Exception as e:  # report the crash as a failed step; later steps still run
            ok, detail = False, "error: %r" % e
        steps.append({"id": sid, "name": name, "ok": bool(ok), "detail": detail})
        print("%s %s %s %s" % (sid, "PASS" if ok else "FAIL", name, detail), flush=True)
    report = summarize(steps)
    with open(os.path.join(ctx.out, "scenario-report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    c = report["counts"]
    summary = "scenario: %d/%d passed" % (c["passed"], c["steps"])
    with open(os.path.join(ctx.out, "summary.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join("%s %s %s" % (s["id"], "PASS" if s["ok"] else "FAIL", s["name"]) for s in steps))
        f.write("\n" + summary + "\n")
    print(summary, flush=True)
    if not report["passed"]:
        print("failed: " + " ".join(s["id"] for s in steps if not s["ok"]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
