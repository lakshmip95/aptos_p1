# Omnichannel inventory reservation & allocation (Problem P1, Level 1–3)

Python 3.12 · FastAPI · asyncpg · Postgres 16 · nginx · two API replicas. Read **DESIGN.md** first.

## Run
```bash
docker compose up -d --build          # db, payment mock, api1, api2, nginx on :8080
pip install -r requirements.txt       # for harness + tests on the host
./verify.sh                           # runs everything below in order (--hot, --chaos for the long ones)
python -m harness.seed                # 5 warehouses, 200 stores, 50 SKUs, ~1,200 units
python -m harness.load                # 5,000 concurrent checkouts + 10% concurrent duplicates + 500-key replay
python -m harness.invariants          # sold+reserved+available=initial, safety, ledger==counters, money vs provider
python -m harness.chaos               # load + kill -9 api1 mid-run + restart + 6 min drain + invariants
RESERVATION_TTL=20 docker compose up -d   # (optional) shorter TTL for quick leak checks; then --wait 40

python -m tests.test_alloc   # no DB needed
pytest tests/test_integration.py          # needs the stack up
python -m harness.alloc_bench             # allocator vs greedy baselines, no DB needed
python -m harness.bench_hotsku --shards 1 16   # Level 3 throughput gain (re-seeds the DB!)
```

## API
`POST /reservations` · `POST /checkout` (both need `Idempotency-Key`; checkout takes `reservation_id` **or** `lines`, optional `destination`)
`GET /orders/{id}` · `GET /orders/{id}/allocation/explain` · `GET /reservations/{id}[/explain]` · `GET /health`.
Checkout codes: `201` confirmed · `402` declined / not charged · `409` OUT_OF_STOCK · `410` reservation expired · `202` `PAYMENT_UNKNOWN` (being reconciled; poll `GET /orders/{id}`).

## Status
* **Verified by running** (`./verify.sh`): allocator unit tests (incl. brute-force equivalence), allocator benchmark, integration tests (last-unit race, safety stock, expiry, idempotent replay, decline, payment-unknown both ways), 5,000-checkout load with 10% concurrent duplicates and 500-key replay, and the invariant checker.
* **Chaos (kill -9 mid-run, 6-minute drain):** `./verify.sh --chaos`. Result on my machine: <PASS/FAIL, date>.
* **Measured results** (my machine, <CPU/RAM>):
  * Load: <N>/s, p95 <ms>, status histogram <paste>
  * Allocator: avg shipments nearest-per-line <x>, greedy-cover <y>, solver <z>; solve p95 <ms>
  * Hot SKU, 1 shard vs 16 shards: <rps> vs <rps> reservations/s
* Not covered: see Known limits.

## Known limits
Single Postgres (no HA); `idempotency` rows never expire; a provider that never answers `cancel` leaves an order in `PAYMENT_UNKNOWN`; plan is fixed at hold time; allocator is exact only inside its 40 ms / 80-candidate budget (`proven_optimal` says which); `ttl_seconds` on `/reservations` can only *shorten* the TTL (test hook).

## With another week
Metrics + tracing (why is checkout slow), reservation-time vs payment-time re-optimisation experiment, idempotency-row TTL job, outbox for order events, property-based tests on the state machine, CI that runs compose + chaos, Postgres failover test.
