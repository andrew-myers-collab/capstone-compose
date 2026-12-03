# capstone-compose

## Problem
Four small tools each solve one warehouse problem: `event-relay-go` (reliable event delivery), `x12-edi-validator` (EDI checks), `inventory-reconciler` (WMS vs ERP stock), and `quality-event-tracker` (nonconformance records). Alone, a visitor cannot see them work as one system. This repository runs them together with one compose file and one scripted scenario that checks every hand-off, from a rejected EDI file to an overdue quality record.

## Architecture

```mermaid
flowchart LR
  scenario[scenario runner] -->|POST /events| relay[event-relay-go]
  relay -->|deliver + retry| receiver[flaky receiver]
  receiver -->|received.jsonl| scenario
  scenario -->|x12val / reconcile| tools[x12-edi-validator + inventory-reconciler]
  scenario -->|node qet| qet[quality-event-tracker]
```

The receiver answers 503 on the first attempt for three keys and 422 for a bad SKU. The relay must retry the first and dead-letter the second.

## Quick start

```sh
scripts/fetch.sh YOUR_GITHUB_OWNER      # clones the four tools into vendor/ (branch main, depth 1)
docker compose up --build --abort-on-container-exit --exit-code-from scenario
cat out/summary.txt
```

Exit code 0 means all nine steps passed. Results go to `out/scenario-report.json` and `out/summary.txt`.

## What each step proves

| Step | Name | Proof |
|---|---|---|
| S1 | EDI gate | Good 945 sample exits 0; `samples/bad/945_bad.edi` exits 1 with SEG002, QTY001, QTY002, ENV005 |
| S2 | Ingest | 20 events give 202; the repeat of CAP-0001 gives 200 with `"duplicate":true` |
| S3 | Delivery | The relay pending queue empties within 45 s |
| S4 | Retry proof | CAP-0003, CAP-0007, CAP-0011 reach the receiver on attempt 2 or later with final status 200 |
| S5 | Dead letter | `/dead` holds exactly one job, CAP-0020 (bad SKU, 422) |
| S6 | Exactly-once | Each of the 19 good keys has exactly one 200 line at the receiver |
| S7 | Reconcile | WMS vs ERP stock with planted defects gives one REC001 and one UNEXPLAINED REC003 |
| S8 | Quality records | Three NC records (one per defect) move to REVIEW; `check` exits 0 |
| S9 | Overdue | On 2026-05-01, `overdue` exits 1 and lists the three NC records |

## Sample output
Pending first CI run. This section will hold output copied from a real GitHub Actions log.

## Unit tests
The scenario logic and the receiver have pure-Python tests that never call Docker or the network:

```sh
python -m unittest discover -s tests -t .
```

## Design notes
- Tool source is fetched (CI uses `actions/checkout`, local runs use `scripts/fetch.sh`), not copied. Each tool stays the single source of truth.
- `versions.txt` lists each tool and its ref. Pin a commit here for a repeatable build.
- The receiver is flaky on purpose. A happy-path receiver cannot prove retry, dead-letter, or exactly-once behavior.
- No service publishes a port. All traffic stays on the compose network.
- Tool commands and CSV headers sit as constants at the top of `capstone/scenario.py`. If a tool README differs, the README wins; change the constant.

## Limits
- The stack and the full scenario are verified only in GitHub Actions. They were never run on the build machine.
- Tools come from branch `main`, not a pinned commit.
- No real database, broker, or TLS.

All data is synthetic.
