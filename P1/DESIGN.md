# Design — Omnichannel inventory reservation and allocation (P1)

## 1. The hard core, named before coding
1. **Zero oversell across replicas without a global lock.** 2. **"Unknown" payment** is neither success nor failure.
3. **Allocation = set cover**; greedy splits shipments. 4. **Saga recovery after `kill -9`**: what is persisted, who resumes.

## 2. Components
```
 client ─▶ nginx (retries POST on the other replica if one dies — safe because of Idempotency-Key)
             ├─▶ api1 ─┐   each replica = FastAPI + 2 background loops
             └─▶ api2 ─┤     • sweeper: expire ACTIVE holds past TTL (no API call needed)
                       │     • recovery: resume orders whose saga lease expired / reconcile PAYMENT_UNKNOWN
                       ▼
                  Postgres 16  ◀── single source of truth + the ONLY concurrency arbiter
                       ▲
        payment mock (harness/) ── idempotent on key, supports query / cancel(void) / refund
```
Modules: `alloc.py` (pure algorithm) · `inventory.py` (stock movement) · `saga.py` (order state machine, recovery) · `main.py` (HTTP, idempotency edge).
Replicas share **no in-process state** (only a read-only cache of node coordinates).

## 3. Data model
* `stock_shard(sku,node,shard, initial, available, reserved, sold, safety)` with DB CHECKs:
  `available+reserved+sold = initial`, `available >= safety`, all counters `>= 0`. **The invariants are enforced by Postgres**, not by application discipline: a bug cannot oversell, it can only fail a transaction.
* `reservations(state ACTIVE|CONFIRMED|ALLOCATED|RELEASED|EXPIRED, plan, explanation, expires_at)` + `holds(reservation, sku,node,shard, qty)` — the ledger behind the `reserved` counter.
* `orders` = the persisted saga (`state`, `lease_owner/lease_until`, `next_attempt_at`, `unknown_since`); `shipments/shipment_lines` = the ledger behind `sold`.
* `idempotency(key PK, request_hash, resource_id, resp_status, resp_body)`.

## 4. Consistency model (chosen on purpose)
* **Stock is strongly consistent per row, READ COMMITTED + conditional UPDATE.** A hold is
  `UPDATE stock_shard SET available=available-q, reserved=reserved+q WHERE … AND available-q >= safety`.
  Two replicas racing for the last unit serialise on that one row lock; the loser's predicate fails → `409 OUT_OF_STOCK`. Locks are row-level and held for one short transaction; there is no table lock, advisory lock or leader.
* **Atomicity of a multi-line cart:** all holds are taken inside one transaction (savepoint per planning attempt). Locks are taken in `(sku,node)` order; the rare deadlock/serialisation error is retried by `db.tx`.
* **Allocation reads are stale-tolerant.** The planner reads a snapshot, then the conditional UPDATEs validate it; if it lost a race it re-plans (≤6 times). A stale read can cost a retry, never correctness.
* **Allocation is decided at hold time**, so the promise to the customer is firm; the saga's "allocate" step converts the *same* holds `reserved → sold` and writes shipments. Trade-off: a plan can be slightly less optimal than one computed later, in exchange for never failing *after* the customer paid.
* **Idempotency:** `INSERT … ON CONFLICT DO NOTHING` on the key. A concurrent duplicate **blocks on the unique index** until the first transaction commits/aborts, so "replay while the first call is still running" needs no extra locking. `/reservations`: key + holds + response commit atomically. `/checkout`: key + order row commit atomically; the **first client-visible response** (terminal state or `PAYMENT_UNKNOWN`) is stored once and replayed verbatim (same order id, same status code). Same key + different body → `422`.

## 5. Payment "unknown"
Timeout/transport error ⇒ state `PAYMENT_UNKNOWN`, **hold is kept**, response is `202`. The reconciler (every replica) asks the provider by key (`order_id`, which is deterministic from the idempotency key): `charged` → continue to allocation; `declined` → release. If the provider still shows nothing after `UNKNOWN_SETTLE_SECONDS`, we **cancel (void) the key** at the provider, which makes a late charge impossible, and only then release → `PAYMENT_FAILED`. If cancel answers `charged` (it raced), we continue. We never release stock while a charge could still land, and never charge twice (provider dedups on key; after a crash we *query before charging*).

## 6. Allocation
Objective: (fewest shipments, shortest total distance, lowest node ids — deterministic ties). Safety stock is subtracted before planning, so it can never be selected.
**Exact branch-and-bound set cover**: incumbent = better of two greedy heuristics (so never worse than greedy); branch on the hardest SKU; siblings are banned after trying a node (each node-set enumerated once); lower bound = nodes needed for the worst SKU even taking the biggest holders first; prune on `depth+bound > best` or equal count with worse distance. **Cost:** exponential worst-case, bounded by a 40 ms wall-clock budget and an 80-node candidate cap; on timeout/cap it returns the incumbent and `proven_optimal=false`. Measured (harness/alloc_bench.py, 205 nodes): p95 ≈ 1 ms. Unit tests check equality with brute force on 300 random instances.

## 7. Saga recovery
Persisted: the `orders` row (state = last completed step), the reservation/holds, the provider-side charge keyed by `order_id`. Every transition is a compare-and-set on `state`; every side effect is idempotent (stock release/allocation is guarded by the *reservation's* state flip; provider calls are keyed). A driver takes a **lease** (`lease_until`, DB clock, 10 s). After `kill -9`, the lease expires and the **recovery loop on any surviving (or restarted) replica** calls `drive()` on the order and continues from the persisted step. A client retry of the same key (nginx fails over) simply waits for that result. Crash windows: before `begin` commits → nothing exists, retry re-executes; after payment but before `PAID` → resume queries the provider, sees `charged`; between `CONFIRMED` flip and shipments → impossible, they are one transaction.

## 8. Level 3 — hot SKUs and "why this node"
* **Sharded counters:** a hot (sku,node) is split into N `stock_shard` rows; each reservation starts at a per-reservation shard offset and uses `FOR UPDATE SKIP LOCKED`, so concurrent holds hit different rows. Invariants hold per shard, therefore in total. `harness/bench_hotsku.py` measures 1 vs N shards.
* **Explain API:** `GET /orders/{id}/allocation/explain` and `/reservations/{id}/explain` return chosen shipments, per-line nearest node and why it was/wasn't used, the greedy baselines, proof/budget status, and nodes hidden by safety stock.

## 9. Failure modes
| Failure | Handling |
|---|---|
| Replica killed mid-checkout | lease expiry → other replica resumes; nginx retries with same key |
| Two replicas drive one order | state CAS + idempotent side effects; loser gets 0 rows and re-reads |
| Cart abandoned | sweeper returns stock after TTL; confirmed holds are exempt (owned by a saga) |
| Provider timeout | `PAYMENT_UNKNOWN` → query → void → release/continue (§5) |
| Deadlock / serialisation error | retried (≤8) with jitter |
| Stale plan | savepoint rollback, re-plan |
| Same key, different body | 422 |
| Postgres down | requests fail; nothing is half-applied (all steps are transactions) |

## 10. Deliberately left out
Real auth; multi-region; per-node reservations being re-optimised after payment (see §4); price changes/promotions; partial fulfilment; DB HA/failover; a retention job for `idempotency`; metrics/tracing (health endpoint only). Residual risk: if the provider *never* answers the cancel call the order stays `PAYMENT_UNKNOWN` holding stock — an ops alert would be the next step.
