"""All stock movement. Every function takes an open connection so callers choose the transaction
boundary. Stock only ever moves with *conditional single-row UPDATEs*; Postgres row locks plus the
CHECK constraints in schema.sql are the only arbiter, so any number of replicas are safe and there
is no table-level or global lock."""
import asyncio, json, uuid
from . import alloc, config


class OutOfStock(Exception):
    pass


class _Stale(Exception):
    """Plan raced with another transaction; roll back this attempt and re-plan."""


NODES: dict = {}   # node id -> (lat, lon); static reference data, cached


async def _ensure_nodes(c, needed):
    if all(n in NODES for n in needed):
        return
    for r in await c.fetch("SELECT id, lat, lon FROM nodes"):
        NODES[r["id"]] = (r["lat"], r["lon"])


async def snapshot(c, skus):
    """caps (online-available per node/sku, safety stock excluded) + what safety stock is hiding."""
    rows = await c.fetch(
        """SELECT sku, node, SUM(available)::int AS onhand, SUM(GREATEST(available - safety, 0))::int AS free
           FROM stock_shard WHERE sku = ANY($1::text[]) GROUP BY sku, node HAVING SUM(available) > 0""", skus)
    caps, blocked = {}, []
    for r in rows:
        if r["free"] > 0:
            caps.setdefault(r["node"], {})[r["sku"]] = r["free"]
        else:
            blocked.append({"sku": r["sku"], "node": r["node"], "on_hand": r["onhand"],
                            "reason": "only safety stock left"})
    return caps, blocked


# ---- taking stock: available -> reserved -------------------------------------------------------
_TAKE = """UPDATE stock_shard SET available = available - $4, reserved = reserved + $4
           WHERE (sku, node, shard) = (SELECT sku, node, shard FROM stock_shard
                                       WHERE sku=$1 AND node=$2 AND shard=$3 AND available - $4 >= safety {lock})
             AND available - $4 >= safety
           RETURNING 1"""
_TAKE_SKIP, _TAKE_WAIT = _TAKE.format(lock="FOR UPDATE SKIP LOCKED"), _TAKE.format(lock="FOR UPDATE")


async def _hold(c, rid, sku, node, shard, q):
    await c.execute("""INSERT INTO holds(reservation_id, sku, node, shard, qty) VALUES($1,$2,$3,$4,$5)
                       ON CONFLICT (reservation_id, sku, node, shard) DO UPDATE SET qty = holds.qty + EXCLUDED.qty""",
                    rid, sku, node, shard, q)


async def _take_node(c, rid, sku, node, q) -> bool:
    shards = [r["shard"] for r in await c.fetch(
        "SELECT shard FROM stock_shard WHERE sku=$1 AND node=$2 ORDER BY shard", sku, node)]
    if not shards:
        return False
    rot = rid.int % len(shards)
    # 1) non-blocking pass over shards, starting at a per-reservation offset (spreads hot SKUs)
    for sh in shards[rot:] + shards[:rot]:
        if await c.fetchval(_TAKE_SKIP, sku, node, sh, q):
            await _hold(c, rid, sku, node, sh, q)
            return True
    # 2) blocking pass in ascending shard order (consistent order => no lock cycles among waiters)
    for sh in shards:
        if await c.fetchval(_TAKE_WAIT, sku, node, sh, q):
            await _hold(c, rid, sku, node, sh, q)
            return True
    # 3) no single shard has q free: assemble q unit by unit across shards
    if len(shards) > 1:
        got = {}
        for _ in range(q):
            for sh in shards:
                if await c.fetchval(_TAKE_WAIT, sku, node, sh, 1):
                    got[sh] = got.get(sh, 0) + 1
                    break
            else:
                return False            # caller rolls back the savepoint (partial units included)
        for sh, n in got.items():
            await _hold(c, rid, sku, node, sh, n)
        return True
    return False


async def create_reservation(c, rid, lines, dest, customer, state, ttl, order_id=None):
    """Plan optimally, then take the holds atomically. Re-plans if it loses a race."""
    demand = {}
    for l in lines:
        q = int(l["qty"])
        if q <= 0:
            raise ValueError("qty must be positive")
        demand[l["sku"]] = demand.get(l["sku"], 0) + q
    exp = await c.fetchval(
        """INSERT INTO reservations(id, customer_id, state, destination, lines, expires_at, order_id)
           VALUES($1,$2,$3,$4,$5, now() + make_interval(secs => $6), $7) RETURNING expires_at""",
        rid, customer, state, dest, demand, float(ttl), order_id)
    for _ in range(6):
        caps, blocked = await snapshot(c, sorted(demand))
        await _ensure_nodes(c, caps)
        origin = (dest["lat"], dest["lon"])
        dist = {n: alloc.haversine_m(origin, NODES[n]) for n in caps}
        res = await asyncio.to_thread(alloc.solve, demand, caps, dist, config.ALLOC_TIME_MS)
        if res is None:
            raise OutOfStock()
        items = sorted((s, n, q) for n, u in res.assignment.items() for s, q in u.items())
        try:
            async with c.transaction():          # savepoint: all-or-nothing per attempt
                for s, n, q in items:
                    if not await _take_node(c, rid, s, n, q):
                        raise _Stale()
        except _Stale:
            continue
        expl = alloc.explain(demand, caps, dist, res, blocked)
        await c.execute("UPDATE reservations SET plan=$2, explanation=$3 WHERE id=$1", rid, res.assignment, expl)
        return {"reservation_id": str(rid), "expires_at": exp.isoformat() if state == "ACTIVE" else None,
                "shipments": res.shipments, "distance_m": res.distance_m,
                "holds": [{"sku": s, "node": n, "qty": q} for s, n, q in items]}
    raise OutOfStock()


async def reserve_idempotent(c, key, req_hash, rid, lines, dest, customer, ttl):
    """One transaction: claim the idempotency key, reserve, record the response.
    A concurrent request with the same key blocks on the unique index until we commit/abort."""
    got = await c.fetchval(
        """INSERT INTO idempotency(key, scope, request_hash, resource_id) VALUES($1,'reservation',$2,$3)
           ON CONFLICT DO NOTHING RETURNING key""", key, req_hash, rid)
    if got is None:
        row = await c.fetchrow("SELECT scope, request_hash, resp_status, resp_body FROM idempotency WHERE key=$1", key)
        if row["scope"] != "reservation" or row["request_hash"] != req_hash:
            return 422, {"error": "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"}
        return row["resp_status"], row["resp_body"]
    try:
        code, body = 201, await create_reservation(c, rid, lines, dest, customer, "ACTIVE", ttl)
    except OutOfStock:
        await c.execute("DELETE FROM reservations WHERE id=$1", rid)   # holds were never kept
        code, body = 409, {"error": "OUT_OF_STOCK"}
    await c.execute("UPDATE idempotency SET resp_status=$2, resp_body=$3 WHERE key=$1", key, code, body)
    return code, body


# ---- giving stock back / finalising -----------------------------------------------------------
async def _return_holds(c, rid):
    for h in await c.fetch("SELECT sku,node,shard,qty FROM holds WHERE reservation_id=$1 ORDER BY sku,node,shard", rid):
        await c.execute("UPDATE stock_shard SET available = available + $4, reserved = reserved - $4 "
                        "WHERE sku=$1 AND node=$2 AND shard=$3", h["sku"], h["node"], h["shard"], h["qty"])


async def release(c, rid, to_state="RELEASED", from_states=("CONFIRMED",)) -> bool:
    """Exactly-once: only the transaction that flips the state moves the stock."""
    if await c.fetchval("UPDATE reservations SET state=$2 WHERE id=$1 AND state = ANY($3::text[]) RETURNING 1",
                        rid, to_state, list(from_states)) is None:
        return False
    await _return_holds(c, rid)
    return True


async def expire(c, rid) -> bool:
    if await c.fetchval("UPDATE reservations SET state='EXPIRED' "
                        "WHERE id=$1 AND state='ACTIVE' AND expires_at <= now() RETURNING 1", rid) is None:
        return False
    await _return_holds(c, rid)
    return True


async def sweep_expired(pool_tx, pool) -> int:
    ids = await pool.fetch("SELECT id FROM reservations WHERE state='ACTIVE' AND expires_at <= now() LIMIT 500")
    n = 0
    for r in ids:
        n += bool(await pool_tx(expire, r["id"]))
    return n


async def commit_allocation(c, order_id, rid) -> bool:
    """reserved -> sold on the exact holds, and write the shipments. One transaction with the order CAS."""
    r = await c.fetchrow("UPDATE reservations SET state='ALLOCATED' WHERE id=$1 AND state='CONFIRMED' "
                         "RETURNING plan, explanation", rid)
    if r is None:
        return False
    for h in await c.fetch("SELECT sku,node,shard,qty FROM holds WHERE reservation_id=$1 ORDER BY sku,node,shard", rid):
        await c.execute("UPDATE stock_shard SET reserved = reserved - $4, sold = sold + $4 "
                        "WHERE sku=$1 AND node=$2 AND shard=$3", h["sku"], h["node"], h["shard"], h["qty"])
    dist = {s["node"]: s["distance_m"] for s in r["explanation"]["shipments"]}
    for node, units in r["plan"].items():
        sid = await c.fetchval("INSERT INTO shipments(order_id, node, distance_m) VALUES($1,$2,$3) RETURNING id",
                               order_id, node, dist[node])
        for sku, q in units.items():
            await c.execute("INSERT INTO shipment_lines(shipment_id, sku, qty) VALUES($1,$2,$3)", sid, sku, q)
    return True
