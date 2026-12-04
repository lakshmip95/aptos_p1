# Omnichannel inventory reservation & allocation (Problem P1, Levels 1–3)

Python 3.12 · FastAPI · asyncpg · Postgres 16 · nginx · two API replicas behind a load balancer.
Read **DESIGN.md** first for the architecture and reasoning.

## Run

```bash
./verify.sh                           # runs everything below in order (--hot and --chaos for the long checks)

docker compose up -d --build          # db, payment mock, api1, api2, nginx on :8080
pip install -r requirements.txt       # for the harness and tests on the host
& "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe" verify.sh                           # runs everything below in order (--hot, --chaos for the long ones)
python -m harness.seed                # 5 warehouses, 200 stores, 50 SKUs, ~1,200 units
python -m harness.load                # 5,000 concurrent checkouts + ~10% concurrent duplicates + 500-key replay
python -m harness.invariants          # stock identity, safety stock, ledger == counters, money vs provider
python -m harness.chaos               # load + kill -9 api1 mid-run + restart + 6 min drain + invariants

python -m tests.test_alloc         # allocator unit tests, no DB needed
pytest tests/test_integration.py               # needs the stack up
python -m harness.alloc_bench                  # allocator vs greedy baselines, no DB needed
python -m harness.bench_hotsku --shards 1 16   # hot-SKU benchmark (re-seeds the DB!)
```

Optional: `RESERVATION_TTL=20 docker compose up -d` shortens the hold time for quick leak checks.

## API

| Endpoint | Purpose |
|---|---|
| `POST /reservations` | Hold a cart's lines for 5 minutes. Needs `Idempotency-Key`. |
| `POST /checkout` | Confirm → pay → allocate → confirm order. Needs `Idempotency-Key`. Body: `reservation_id` **or** `lines`, optional `destination`. |
| `GET /orders/{id}` | Current order state. |
| `GET /orders/{id}/allocation/explain` | Why each node was chosen (Level 3). |
| `GET /reservations/{id}` and `/reservations/{id}/explain` | Reservation state and allocation explanation. |
| `GET /health` | Liveness and replica id. |

Checkout status codes: `201` confirmed · `402` payment declined or not charged · `409` OUT_OF_STOCK · `410` reservation expired · `202` PAYMENT_UNKNOWN (being reconciled; poll `GET /orders/{id}`) · `422` same key reused with a different body.

## What is implemented

**Level 1:** reservations with expiry and zero oversell on two replicas; checkout saga with undo on decline; idempotency keys on every write.
**Level 2:** payment "unknown" handled (query, then void, then release or continue); exact allocation that beats greedy; recovery after `kill -9` with no leaked reservations.
**Level 3:** sharded stock counters for hot SKUs; allocation explanation API. See the hot-SKU result below: the sharding is implemented, but I did not measure a throughput gain.

## Verification

Everything below comes from `./verify.sh --hot --chaos` on my machine (<CPU / RAM / OS>, <date>).

| Check | Result |
|---|---|
| Allocator unit tests (incl. equality with brute force on 300 random instances) | 6/6 pass |
| Integration tests (hold + expiry, last-unit race, safety stock, fewest shipments, idempotent replay while first call is running, decline, payment-unknown charged, payment-unknown not charged, concurrent reservations never oversell) | 9/9 pass |
| Load: 5,000 concurrent checkouts, 500 concurrent clients | 85–88 checkouts/s; p50 ≈ 4.1–4.3 s; p95 ≈ 14.4–14.8 s |
| Load outcomes (typical run) | 351 created · 4,550 out of stock · 71 declined · 28 returned `202`, of which 16 later confirmed and 12 were voided and released |
| Idempotency | ~10% of keys sent twice concurrently with identical responses; 500 replayed keys, 0 differing; 5,000 orders for 5,000 unique keys |
| Invariants after load | All hold. Sold 1,060 of 1,200 units; no safety-stock breach; counters match the holds ledger and the shipments ledger; every charge at the provider matches an order and vice versa |
| Chaos: `kill -9` api1 3 s into the load, restart after 5 s, 6-minute drain | Load finished with 0 failed replays and 0 differing; afterwards `reserved = 0`, no open sagas, all invariants hold. Final: 343 confirmed, 4,607 out of stock, 43 declined, 7 voided; sold 1,060 |
| Allocator vs greedy (500 generated instances, 205 nodes, half adversarial) | Average shipments: nearest-per-line 5.05, greedy cover 1.84, solver 1.52. Solver strictly better than nearest-per-line on 498/500. Solve time p50 ≈ 0.5 ms, p95 ≈ 1.0–1.3 ms, max 2.9 ms |

Counting check: in each run, (confirmed − created `201`s) + voided = the number of `202` responses, so every payment-unknown order ended in a correct final state.

### Hot-SKU benchmark: no measured gain

| Shards on one hot (SKU, node) | Reservations/s |
|---|---|
| 1 | 126 |
| 16 | 128 |

Sharding did **not** change throughput in this setup, so I make no throughput claim for it. My hypothesis (not verified) is that the limit is elsewhere, most likely each replica running a single Python process (`--workers 1`) and HTTP/DB round-trips, not row-lock contention. The next experiment would be 4 workers per replica, then rerunning the benchmark. The shards are still correct: the invariants hold per shard, therefore in total.

### Throughput

About 85–88 checkouts/s with a p95 of ~14 s at 500 concurrent clients. The brief sets no latency target. I did not profile where the time goes.

## Known limits

- Single Postgres, no HA or failover test.
- The chaos run kills a replica once, at a fixed time, and I did not confirm that an order was mid-saga at that exact moment. The recovery path is covered by design and by the passing invariants, not by a targeted assertion.
- `idempotency` rows are never deleted.
- If the payment provider never answers the cancel call, an order stays `PAYMENT_UNKNOWN` and its stock stays held. An alert would be the next step.
- The shipping plan is fixed at hold time, so it can be slightly less optimal than one computed after payment (see DESIGN.md).
- The allocator is exact only within its 40 ms / 80-candidate budget; the explanation's `proven_optimal` flag says when it was cut short.
- `ttl_seconds` on `/reservations` can only shorten the TTL. It is a test hook.
- Not built: authentication, multi-region, promotions or pricing, partial fulfilment, metrics and tracing.

## With another week

1. Find the throughput bottleneck: profile, try multiple workers per replica, rerun the hot-SKU benchmark.
2. A targeted crash test that kills a replica at each saga step (after payment, before allocation, and so on) and asserts recovery, not just one timed kill.
3. Metrics and tracing so "why is checkout slow" can be answered.
4. A job to expire old idempotency rows.
5. An outbox for order events; property-based tests on the order state machine.
6. CI that runs compose, the integration tests and the chaos run.
7. A Postgres failover test.