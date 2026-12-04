# Design: Omnichannel Inventory Reservation and Allocation (P1)

## 1. The four hard problems

Everything below exists to solve these, so they are named up front:

1. **No overselling across replicas, without a global lock.**
2. **"Unknown" payment results.** A timeout is neither success nor failure.
3. **Allocation is a set-cover problem.** A greedy approach splits orders into more shipments than necessary.
4. **Recovery after `kill -9`.** What state is saved, and who resumes the work?

---

## 2. Architecture

```
 client ─▶ nginx ─┬─▶ api1 ─┐
                  └─▶ api2 ─┤
                            ▼
                       Postgres 16
                            ▲
                  payment mock (harness/)
```

- **nginx** retries a POST on the other replica if one dies. This is safe because every request carries an `Idempotency-Key`.
- **Each replica** runs FastAPI plus two background loops:
  - **Sweeper:** expires ACTIVE holds past their TTL, with no API call needed.
  - **Recovery:** resumes orders whose saga lease expired, and reconciles `PAYMENT_UNKNOWN` orders.
- **Postgres** is the single source of truth and the *only* concurrency arbiter.
- **Payment mock** is idempotent on the key and supports query, cancel (void), and refund.

**Modules**

| Module | Responsibility |
|---|---|
| `alloc.py` | Pure allocation algorithm |
| `inventory.py` | Stock movement |
| `saga.py` | Order state machine and recovery |
| `main.py` | HTTP layer and idempotency edge |

Replicas share **no in-process state**, apart from a read-only cache of node coordinates.

---

## 3. Data model

**`stock_shard`** — `(sku, node, shard, initial, available, reserved, sold, safety)`

Postgres CHECK constraints enforce:
- `available + reserved + sold = initial`
- `available >= safety`
- all counters `>= 0`

The database enforces these invariants, not application discipline. A bug can fail a transaction, but it cannot oversell.

**Other tables**

| Table | Purpose |
|---|---|
| `reservations` | State (`ACTIVE`, `CONFIRMED`, `ALLOCATED`, `RELEASED`, `EXPIRED`), plan, explanation, `expires_at` |
| `holds` | Per-line ledger behind the `reserved` counter: `(reservation, sku, node, shard, qty)` |
| `orders` | The persisted saga: `state`, `lease_owner`, `lease_until`, `next_attempt_at`, `unknown_since` |
| `shipments` / `shipment_lines` | Ledger behind the `sold` counter |
| `idempotency` | `key` (PK), `request_hash`, `resource_id`, `resp_status`, `resp_body` |

---

## 4. Consistency model

These choices were made deliberately.

### Stock: strongly consistent per row
Isolation is `READ COMMITTED` with a conditional UPDATE. A hold looks like:

```sql
UPDATE stock_shard
SET available = available - q, reserved = reserved + q
WHERE ... AND available - q >= safety
```

If two replicas race for the last unit, they serialize on that row's lock. The loser's predicate fails and it gets `409 OUT_OF_STOCK`. Locks are row-level and held for one short transaction. There is no table lock, advisory lock, or leader.

### Multi-line carts are atomic
- All holds are taken in one transaction, with a savepoint per planning attempt.
- Locks are taken in `(sku, node)` order.
- The rare deadlock or serialization error is retried by `db.tx`.

### Allocation reads may be stale
The planner reads a snapshot, then the conditional UPDATEs validate it. If it lost a race, it re-plans (up to 6 times). A stale read can cost a retry, but never correctness.

### Allocation is decided at hold time
The promise to the customer is firm. The saga's "allocate" step converts the *same* holds from `reserved` to `sold` and writes shipments.

- **Trade-off:** the plan may be slightly less optimal than one computed later.
- **Benefit:** allocation never fails after the customer has paid.

### Idempotency
- `INSERT ... ON CONFLICT DO NOTHING` on the key.
- A concurrent duplicate **blocks on the unique index** until the first transaction commits or aborts, so replaying a request while the first is still running needs no extra locking.
- **`/reservations`:** key, holds, and response commit atomically.
- **`/checkout`:** key and order row commit atomically. The first client-visible response (a terminal state or `PAYMENT_UNKNOWN`) is stored once and replayed verbatim, with the same order id and status code.
- Same key with a different body returns `422`.

---

## 5. Handling "unknown" payments

On a timeout or transport error:

1. Set the order to `PAYMENT_UNKNOWN`.
2. **Keep the hold.**
3. Respond `202`.

Every replica's reconciler then asks the provider about the payment, using the key (`order_id`, which is deterministic from the idempotency key):

| Provider says | Action |
|---|---|
| `charged` | Continue to allocation |
| `declined` | Release the hold |
| Nothing, after `UNKNOWN_SETTLE_SECONDS` | **Cancel (void) the key**, then release and set `PAYMENT_FAILED` |
| Cancel answers `charged` (it raced) | Continue to allocation |

Voiding the key makes a late charge impossible, so stock is only released once no charge can land.

**Guarantees**
- We never release stock while a charge could still land.
- We never charge twice. The provider dedups on key, and after a crash we *query before charging*.

---

## 6. Allocation

**Objective, in priority order:**
1. Fewest shipments
2. Shortest total distance
3. Lowest node ids (a deterministic tie-break)

Safety stock is subtracted before planning, so it can never be selected.

### Algorithm: exact branch-and-bound set cover
- **Starting point:** the better of two greedy heuristics, so the result is never worse than greedy.
- **Branching:** on the hardest SKU. After a node is tried, it is banned from sibling branches, so each node set is enumerated once.
- **Lower bound:** the number of nodes needed for the worst SKU, even when taking the biggest holders first.
- **Pruning:** when `depth + bound > best`, or when the count ties but distance is worse.

### Cost
- Worst case is exponential, so it is bounded by a **40 ms** wall-clock budget and an **80-node** candidate cap.
- On timeout or cap, it returns the incumbent plan with `proven_optimal=false`.
- **Measured** (`harness/alloc_bench.py`, 205 nodes): p95 ≈ 1 ms.
- Unit tests check equality with brute force on 300 random instances.

---

## 7. Saga recovery

**What is persisted**
- The `orders` row, where `state` is the last completed step
- The reservation and its holds
- The provider-side charge, keyed by `order_id`

**Safety rules**
- Every transition is a compare-and-set on `state`.
- Every side effect is idempotent:
  - Stock release and allocation are guarded by the *reservation's* state flip.
  - Provider calls are keyed.

**How recovery works**
1. A driver takes a **lease** (`lease_until`, using the DB clock, 10 s).
2. After `kill -9`, the lease expires.
3. The recovery loop on *any* surviving or restarted replica calls `drive()` on the order and continues from the persisted step.
4. If the client retries the same key (nginx fails over), it simply waits for that result.

**Crash windows**

| Crash happens... | Result |
|---|---|
| Before `begin` commits | Nothing exists; the retry re-executes |
| After payment, before `PAID` | Resume queries the provider and sees `charged` |
| Between the `CONFIRMED` flip and shipments | Impossible; they are one transaction |

---

## 8. Level 3: hot SKUs and "why this node"

### Sharded counters
- A hot `(sku, node)` is split into N `stock_shard` rows.
- Each reservation starts at its own shard offset and uses `FOR UPDATE SKIP LOCKED`, so concurrent holds hit different rows.
- Invariants hold per shard, and therefore in total.
- `harness/bench_hotsku.py` measures 1 shard vs N shards.

### Explain API
- `GET /orders/{id}/allocation/explain`
- `GET /reservations/{id}/explain`

Both return:
- The chosen shipments
- The nearest node per line, and why it was or wasn't used
- The greedy baselines
- Proof and budget status
- Nodes hidden by safety stock

---

## 9. Failure modes

| Failure | Handling |
|---|---|
| Replica killed mid-checkout | Lease expires and another replica resumes; nginx retries with the same key |
| Two replicas drive one order | State CAS plus idempotent side effects; the loser gets 0 rows and re-reads |
| Cart abandoned | Sweeper returns stock after TTL; confirmed holds are exempt because a saga owns them |
| Provider timeout | `PAYMENT_UNKNOWN`, then query, void, and release or continue (§5) |
| Deadlock / serialization error | Retried up to 8 times with jitter |
| Stale plan | Savepoint rollback, then re-plan |
| Same key, different body | `422` |
| Postgres down | Requests fail; nothing is half-applied, since every step is a transaction |

---

## 10. Deliberately left out

- Real auth
- Multi-region
- Re-optimizing per-node reservations after payment (see §4)
- Price changes and promotions
- Partial fulfilment
- DB HA and failover
- A retention job for `idempotency`
- Metrics and tracing (health endpoint only)

**Residual risk:** if the provider *never* answers the cancel call, the order stays `PAYMENT_UNKNOWN` and keeps holding stock. An ops alert is the natural next step.