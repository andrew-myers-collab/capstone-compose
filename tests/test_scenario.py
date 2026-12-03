import csv
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from capstone import scenario as sc
from capstone.receiver import make_handler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class EventTests(unittest.TestCase):
    def setUp(self):
        self.events = sc.build_events(20)

    def test_count(self):
        self.assertEqual(len(self.events), 20)

    def test_keys_unique(self):
        keys = [e["key"] for e in self.events]
        self.assertEqual(len(set(keys)), 20)
        self.assertEqual(keys[0], "CAP-0001")
        self.assertEqual(keys[-1], "CAP-0020")

    def test_last_has_bad_sku(self):
        self.assertEqual(self.events[-1]["event"]["sku"], "DEMO-BAD-SKU")
        self.assertTrue(all(e["event"]["sku"] != "DEMO-BAD-SKU" for e in self.events[:-1]))

    def test_seed_repeatable(self):
        self.assertEqual(self.events, sc.build_events(20))

    def test_fields_complete(self):
        for e in self.events:
            ev = e["event"]
            self.assertEqual(set(ev), {"event_type", "sku", "warehouse", "lot", "qty"})
            self.assertEqual(ev["event_type"], "shipment.created")
            self.assertIn(ev["warehouse"], ("W1", "W2"))
            self.assertIn(ev["lot"], ("L01", "L02"))
            self.assertGreater(ev["qty"], 0)


class StockTests(unittest.TestCase):
    def setUp(self):
        self.good = [e["event"] for e in sc.build_events(20)[:-1]]
        self.rows = sc.stock_from_events(self.good, sc.WMS_AS_OF)

    def test_sums_by_key(self):
        self.assertEqual(sum(r["qty"] for r in self.rows), sum(e["qty"] for e in self.good))
        keys = [(r["sku"], r["warehouse"], r["lot"]) for r in self.rows]
        self.assertEqual(len(keys), len(set(keys)))
        events = [{"sku": "A", "warehouse": "W1", "lot": "L01", "qty": 2},
                  {"sku": "A", "warehouse": "W1", "lot": "L01", "qty": 3}]
        self.assertEqual(sc.stock_from_events(events, "x")[0]["qty"], 5)

    def test_as_of_set(self):
        self.assertTrue(all(r["as_of"] == sc.WMS_AS_OF for r in self.rows))

    def test_erp_plant_short_by_seven(self):
        erp = sc.plant_erp_defects(self.rows)
        wms = {(r["sku"], r["warehouse"], r["lot"]): r["qty"] for r in self.rows}
        diffs = [wms[(r["sku"], r["warehouse"], r["lot"])] - r["qty"] for r in erp]
        self.assertEqual(sorted(d for d in diffs if d), [7])

    def test_erp_plant_removes_one_key(self):
        erp = sc.plant_erp_defects(self.rows)
        self.assertEqual(len(erp), len(self.rows) - 1)
        self.assertEqual(self.rows[0]["qty"], sc.stock_from_events(self.good, "x")[0]["qty"])  # input unchanged

    def test_csv_header(self):
        path = os.path.join(tempfile.mkdtemp(), "s.csv")
        sc.write_csv(path, sc.STOCK_HEADER, self.rows)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "sku,warehouse,lot,qty,uom,as_of")
        erp = sc.to_erp_rows(sc.plant_erp_defects(self.rows))
        sc.write_csv(path, sc.ERP_STOCK_HEADER, erp)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "item,warehouse,lot,qty,uom,as_of")
            self.assertTrue(f.readline().startswith("DEMO-100"))
        self.assertEqual(sc.WMS_ADJ_HEADER, "adj_id,sku,warehouse,lot,qty_delta,uom,reason,posted_at,ref")
        self.assertEqual(sc.ERP_ADJ_HEADER, "txn_id,item,warehouse,lot,qty_delta,uom,reason_code,posted_at,ref")
        self.assertEqual(sc.UOM_HEADER, "item,uom,base_per_uom")


class CheckerTests(unittest.TestCase):
    def line(self, key, attempt, status):
        return {"key": key, "attempt": attempt, "status": status, "body": {}}

    def test_pending_empty(self):
        self.assertTrue(sc.check_pending_empty([])[0])
        self.assertTrue(sc.check_pending_empty({"events": []})[0])

    def test_pending_not_empty(self):
        self.assertFalse(sc.check_pending_empty([{"key": "CAP-0001"}])[0])

    def test_dead_count_one(self):
        self.assertTrue(sc.check_dead([{"key": "CAP-0020"}])[0])
        self.assertFalse(sc.check_dead([{"key": "CAP-0020"}, {"key": "CAP-0019"}])[0])

    def test_dead_key_wrong(self):
        self.assertFalse(sc.check_dead({"jobs": [{"key": "CAP-0019"}]})[0])

    def test_exactly_once_pass(self):
        lines = [self.line("CAP-0001", 1, 200), self.line("CAP-0003", 1, 503), self.line("CAP-0003", 2, 200)]
        self.assertTrue(sc.check_exactly_once(lines, ["CAP-0001", "CAP-0003"])[0])

    def test_duplicate_200_fails(self):
        lines = [self.line("CAP-0001", 1, 200), self.line("CAP-0001", 2, 200)]
        self.assertFalse(sc.check_exactly_once(lines, ["CAP-0001"])[0])

    def test_missing_key_fails(self):
        self.assertFalse(sc.check_exactly_once([self.line("CAP-0001", 1, 200)], ["CAP-0001", "CAP-0002"])[0])

    def test_retry_needs_attempt_two(self):
        once = [self.line("CAP-0003", 1, 200)]
        self.assertFalse(sc.check_retry(once, {"CAP-0003"})[0])
        twice = [self.line("CAP-0003", 1, 503), self.line("CAP-0003", 2, 200)]
        self.assertTrue(sc.check_retry(twice, {"CAP-0003"})[0])

    def test_summarize_one_failed(self):
        steps = [{"id": "S1", "name": "a", "ok": True, "detail": ""},
                 {"id": "S2", "name": "b", "ok": False, "detail": ""}]
        rep = sc.summarize(steps)
        self.assertFalse(rep["passed"])
        self.assertEqual(rep["counts"], {"steps": 2, "passed": 1, "failed": 1})
        self.assertTrue(sc.summarize(steps[:1])["passed"])

    def test_findings(self):
        good = {"findings": [{"rule_id": "REC001", "severity": "high"},
                             {"rule_id": "REC003", "status": "UNEXPLAINED", "severity": "high"},
                             {"rule_id": "REC009", "severity": "low"}]}
        self.assertTrue(sc.check_findings(good)[0])
        good["findings"].append({"rule_id": "REC004", "severity": "medium"})
        self.assertFalse(sc.check_findings(good)[0])

    def test_findings_other_field_names(self):
        data = [{"Rule": "REC001", "Severity": "HIGH"},
                {"code": "REC003", "classification": "unexplained", "level": "high"}]
        self.assertTrue(sc.check_findings(data)[0])
        data[1]["classification"] = "EXPLAINED"
        self.assertFalse(sc.check_findings(data)[0])

    def test_overdue_parse(self):
        text = ("OVERDUE (3)\n"
                "  NC-0001    medium  REVIEW          due 2026-04-16   15 days late   Ops Lead\n"
                "  NC-0002    medium  REVIEW          due 2026-04-16   15 days late   Ops Lead\n"
                "  NC-0003    medium  REVIEW          due 2026-04-16   15 days late   Ops Lead\n"
                "DUE SOON within 14 days (0)\n"
                "  (none)\n")
        self.assertEqual(sc.overdue_nc(text), ["NC-0001", "NC-0002", "NC-0003"])
        later = "OVERDUE (1)\n  NC-0001  x\nDUE SOON within 14 days (1)\n  NC-0002  y\n"
        self.assertEqual(sc.overdue_nc(later), ["NC-0001"])
        js = json.dumps({"items": [{"id": "NC-0001", "state": "OVERDUE"}, {"id": "NC-0002", "state": "DUE"}]})
        self.assertEqual(sc.overdue_nc(js), ["NC-0001"])


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.log = os.path.join(self.dir, "received.jsonl")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.log))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def post(self, key, sku="DEMO-1001"):
        body = json.dumps({"event_type": "shipment.created", "sku": sku, "warehouse": "W1",
                           "lot": "L01", "qty": 1}).encode()
        req = urllib.request.Request(self.url + "/events", data=body, method="POST",
                                     headers={"Idempotency-Key": key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def lines(self):
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(l) for l in f]

    def test_attempt_counter_per_key(self):
        self.post("CAP-0001")
        self.post("CAP-0001")
        self.post("CAP-0002")
        self.assertEqual([(l["key"], l["attempt"]) for l in self.lines()],
                         [("CAP-0001", 1), ("CAP-0001", 2), ("CAP-0002", 1)])

    def test_flaky_then_ok(self):
        self.assertEqual(self.post("CAP-0003"), 503)
        self.assertEqual(self.post("CAP-0003"), 200)

    def test_bad_sku_422(self):
        self.assertEqual(self.post("CAP-0020", "DEMO-BAD-SKU"), 422)

    def test_log_line_shape(self):
        self.post("CAP-0001")
        line = self.lines()[0]
        self.assertEqual(set(line), {"key", "attempt", "status", "body"})
        self.assertEqual(line["status"], 200)
        self.assertEqual(line["body"]["sku"], "DEMO-1001")


class FileTests(unittest.TestCase):
    def test_compose_services(self):
        text = read("compose.yaml")
        for name in ("relay", "receiver", "scenario"):
            self.assertRegex(text, r"(?m)^  %s:\s*$" % name)

    def test_no_public_ports(self):
        text = read("compose.yaml")
        in_ports = False
        for line in text.splitlines():
            if re.match(r"^\s+ports:", line):
                in_ports = True
                continue
            if in_ports and re.match(r"^\s+-\s", line):
                self.assertIn("127.0.0.1:", line)
            else:
                in_ports = False

    def test_no_latest_tag(self):
        for name in ("docker/relay.Dockerfile", "docker/scenario.Dockerfile", "compose.yaml"):
            self.assertNotIn("latest", read(name), name)


class FetchTests(unittest.TestCase):
    @unittest.skipIf(shutil.which("sh") is None, "sh not available")
    def test_fetch_needs_owner(self):
        env = {k: v for k, v in os.environ.items() if k != "CAPSTONE_OWNER"}
        p = subprocess.run(["sh", os.path.join(ROOT, "scripts", "fetch.sh")], env=env,
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_versions_four_lines(self):
        lines = [l for l in read("versions.txt").splitlines() if l.strip()]
        self.assertEqual(len(lines), 4)
        self.assertTrue(all(len(l.split()) == 2 for l in lines))


if __name__ == "__main__":
    unittest.main()
