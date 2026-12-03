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
ADJ_HEADER = "sku,warehouse,lot,qty,reason,ref"
UOM_HEADER = "sku,uom,factor"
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
    items = _as_list(data, ("findings", "items")) or []
    rule = lambda f: f.get("rule_id") or f.get("rule") or f.get("code")
    rec001 = [f for f in items if rule(f) == "REC001"]
    rec003 = [f for f in items if rule(f) == "REC003" and str(f.get("status", "")).upper() == "UNEXPLAINED"]
    others = [f for f in items if f not in rec001 and f not in rec003
              and str(f.get("severity", "")).lower() in ("high", "medium")]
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
    erp = plant_erp_defects(stock_from_events(erp_events, ERP_AS_OF))
    paths = {n: os.path.join(work, n) for n in
             ("wms_stock.csv", "erp_stock.csv", "wms_adjustments.csv", "erp_adjustments.csv", "uom.csv")}
    write_csv(paths["wms_stock.csv"], STOCK_HEADER, wms)
    write_csv(paths["erp_stock.csv"], STOCK_HEADER, erp)
    write_csv(paths["wms_adjustments.csv"], ADJ_HEADER, [])
    write_csv(paths["erp_adjustments.csv"], ADJ_HEADER, [])
    skus = sorted({r["sku"] for r in wms})
    write_csv(paths["uom.csv"], UOM_HEADER, [{"sku": s, "uom": "EA", "factor": 1} for s in skus])
    env = {"PYTHONPATH": os.pathsep.join([repo, os.path.join(repo, "src")])}
    rc, out, err = run([sys.executable, "-m", "inventory_reconciler", "reconcile",
                        "--wms", paths["wms_stock.csv"], "--erp", paths["erp_stock.csv"],
                        "--wms-adjustments", paths["wms_adjustments.csv"],
                        "--erp-adjustments", paths["erp_adjustments.csv"],
                        "--uom", paths["uom.csv"], "--out", work], repo, env)
    try:
        with open(os.path.join(work, "findings.json"), encoding="utf-8") as f:
            ok, detail = check_findings(json.load(f))
    except (OSError, ValueError) as e:
        ok, detail = False, "no findings.json: %s %s" % (e, err.strip()[:200])
    return ok and rc == 1, "rc=%d %s" % (rc, detail)


def qet(ctx, *args):
    repo = os.path.join(ctx.vendor, "quality-event-tracker")
    store = os.path.join(ctx.out, "qet-store.json")
    return run(["node", "qet", *args, "--store", store], repo)


def s8_quality(ctx):
    store = os.path.join(ctx.out, "qet-store.json")
    if os.path.exists(store):
        os.remove(store)
    titles = ["EDI 945 rejected: " + os.path.basename(ctx.notes.get("edi_bad", "945_bad.edi")),
              "Dead letter event CAP-0020 (DEMO-BAD-SKU)",
              "Unexplained stock drift of 7 units"]
    ids, errors = [], []
    for title in titles:
        rc, out, err = qet(ctx, "new", "NC", "--title", title, "--owner", "Ops Lead", "--today", "2026-03-02")
        m = re.search(r"\bNC-\d+\b", out)
        if rc != 0 or not m:
            errors.append("new rc=%d %s" % (rc, (out + err).strip()[:120]))
            continue
        ids.append(m.group(0))
        rc, out, err = qet(ctx, "move", m.group(0), "REVIEW", "--today", "2026-03-02")
        if rc != 0:
            errors.append("move %s rc=%d %s" % (m.group(0), rc, (out + err).strip()[:120]))
    rc, out, err = qet(ctx, "check", "--today", "2026-03-02")
    try:
        with open(store, encoding="utf-8") as f:
            data = json.load(f)
        recs = _as_list(data, ("records", "items", "events")) or []
        nc = [r for r in recs if r.get("type") == "NC" or str(r.get("id", "")).startswith("NC")]
    except (OSError, ValueError):
        nc = []
    ok = len(nc) == 3 and rc == 0 and not errors
    return ok, "nc=%d ids=%s check rc=%d %s" % (len(nc), ids, rc, "; ".join(errors))


def s9_overdue(ctx):
    rc, out, err = qet(ctx, "overdue", "--today", "2026-05-01")
    lines = [l for l in out.splitlines() if "OVERDUE" in l and "NC" in l]
    return rc == 1 and len(lines) == 3, "rc=%d overdue_nc=%d" % (rc, len(lines))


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
