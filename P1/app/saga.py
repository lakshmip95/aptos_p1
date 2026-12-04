"""Checkout saga. The saga *is* the orders row: `state` is the persisted step and every transition is a
compare-and-set (UPDATE ... WHERE state = <expected>). Any replica can resume any non-terminal order:

  NEW -> RESERVED -> PAYING -> PAID -> CONFIRMED
                        |  -> PAYMENT_DECLINED            (holds released)
                        +----> PAYMENT_UNKNOWN -> PAID | PAYMENT_DECLINED | PAYMENT_FAILED
  NEW -> OUT_OF_STOCK | RESERVATION_EXPIRED

Who resumes after kill -9? The recovery loop that runs on every replica: it picks orders whose lease
(a DB-clock timestamp) has expired and calls drive(). Steps are idempotent, so two drivers are harmless.
"""
import asyncio, json, logging, random, uuid
from fastapi import HTTPException
from . import config, db, inventory, payments

log = logging.getLogger("saga")
TERMINAL = ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "OUT_OF_STOCK", "RESERVATION_EXPIRED", "ALLOCATION_FAILED")
HTTP = {"CONFIRMED": 201, "PAYMENT_DECLINED": 402, "PAYMENT_FAILED": 402, "OUT_OF_STOCK": 409,
        "RESERVATION_EXPIRED": 410, "ALLOCATION_FAILED": 500, "PAYMENT_UNKNOWN": 202}
NS = uuid.UUID("6f1d1c52-8f7e-4a39-9a0c-5d0c2b6f7a11")


def order_id_for(key: str) -> uuid.UUID:           # deterministic: same key -> same order, everywhere
    return uuid.uuid5(NS, "order:" + key)


class Lost(Exception):
    """Another driver already advanced this order."""


async def begin(c, key, req_hash, body, token):
    oid = order_id_for(key)
    got = await c.fetchval("""INSERT INTO idempotency(key, scope, request_hash, resource_id) VALUES($1,'checkout',$2,$3)
                              ON CONFLICT DO NOTHING RETURNING key""", key, req_hash, oid)
    if got is None:                                  # (blocks until a concurrent first call commits)
        row = await c.fetchrow("SELECT scope, request_hash FROM idempotency WHERE key=$1", key)
        if row["scope"] != "checkout" or row["request_hash"] != req_hash:
            raise HTTPException(422, "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST")
        return oid, False
    rid = uuid.UUID(body["reservation_id"]) if body.get("reservation_id") else None
    cart = {"lines": body.get("lines"), "destination": body.get("destination") or config.DEFAULT_DEST}
    await c.execute("""INSERT INTO orders(id, idempotency_key, customer_id, state, reservation_id, cart, lease_owner, lease_until)
                       VALUES($1,$2,$3,'NEW',$4,$5,$6, now() + make_interval(secs => $7))""",
                    oid, key, body.get("customer_id"), rid, cart, token, config.LEASE_SECONDS)
    return oid, True


async def _cas(oid, frm, to, extra=""):
    return await db.pool.fetchval(f"UPDATE orders SET state=$3, updated_at=now(){extra} WHERE id=$1 AND state=$2 RETURNING 1",
                                  oid, frm, to)


async def _fail(o, frm, to):
    """Compensation: flip the order and give the stock back in ONE transaction."""
    async def work(c):
        if await c.fetchval("UPDATE orders SET state=$3, updated_at=now() WHERE id=$1 AND state=$2 RETURNING 1",
                            o["id"], frm, to):
            if o["reservation_id"]:
                await inventory.release(c, o["reservation_id"], "RELEASED", ("CONFIRMED",))
    await db.tx(work)
    return "continue"


# ---- steps ---------------------------------------------------------------------------------------
async def step_new(o):
    oid, cart = o["id"], o["cart"]

    async def work(c):
        if o["reservation_id"]:                                   # confirm an existing hold
            rid = o["reservation_id"]
            r = await c.fetchrow("UPDATE reservations SET state='CONFIRMED', order_id=$2 "
                                 "WHERE id=$1 AND state='ACTIVE' AND expires_at > now() RETURNING lines", rid, oid)
            if r is None:
                r = await c.fetchrow("SELECT lines FROM reservations WHERE id=$1 AND state='CONFIRMED' AND order_id=$2", rid, oid)
                if r is None:
                    return "expired"
            lines = r["lines"]
        else:                                                      # inline cart: hold directly in CONFIRMED state
            rid = uuid.uuid5(oid, "reservation")
            res = await inventory.create_reservation(c, rid, cart["lines"], cart["destination"], o["customer_id"],
                                                     "CONFIRMED", config.RESERVATION_TTL, order_id=oid)
            lines = {h["sku"]: 0 for h in res["holds"]}
            for h in res["holds"]:
                lines[h["sku"]] += h["qty"]
        prices = {r["id"]: r["price_minor"] for r in await c.fetch(
            "SELECT id, price_minor FROM skus WHERE id = ANY($1::text[])", list(lines))}
        amount = sum(prices[s] * q for s, q in lines.items())
        if not await c.fetchval("UPDATE orders SET state='RESERVED', reservation_id=$2, amount_minor=$3, updated_at=now() "
                                "WHERE id=$1 AND state='NEW' RETURNING 1", oid, rid, amount):
            raise Lost()                                           # rolls back the holds too
        return "ok"
    try:
        out = await db.tx(work)
    except inventory.OutOfStock:
        await _cas(oid, "NEW", "OUT_OF_STOCK"); return "continue"
    except Lost:
        return "continue"
    if out == "expired":
        await _cas(oid, "NEW", "RESERVATION_EXPIRED")
    return "continue"


async def step_reserved(o):
    await _cas(o["id"], "RESERVED", "PAYING")
    return "continue"


async def _apply_payment(o, st, frm):
    if st == "charged":
        await _cas(o["id"], frm, "PAID"); return "continue"
    if st == "declined":
        return await _fail(o, frm, "PAYMENT_DECLINED")
    if st == "cancelled":
        return await _fail(o, frm, "PAYMENT_FAILED")
    # unknown / processing / provider unreachable: neither success nor failure -> park, keep the hold
    if frm == "PAYING":
        await db.pool.execute("UPDATE orders SET state='PAYMENT_UNKNOWN', unknown_since=now(), updated_at=now(), "
                              "next_attempt_at = now() + make_interval(secs => $2) WHERE id=$1 AND state='PAYING'",
                              o["id"], config.RECONCILE_INTERVAL)
    else:
        await db.pool.execute("UPDATE orders SET next_attempt_at = now() + make_interval(secs => $2) WHERE id=$1",
                              o["id"], config.RECONCILE_INTERVAL)
    return "park"


async def step_paying(o):
    key = str(o["id"])
    st = await payments.query(key)             # after a crash we must ask before charging again
    if st == "not_found":
        st = await payments.charge(key, o["amount_minor"])   # provider de-duplicates on key anyway
    return await _apply_payment(o, st, "PAYING")


async def step_unknown(o):
    key = str(o["id"])
    st = await payments.query(key)
    if st in ("charged", "declined"):
        return await _apply_payment(o, st, "PAYMENT_UNKNOWN")
    age = await db.pool.fetchval("SELECT extract(epoch FROM now() - unknown_since) FROM orders WHERE id=$1", o["id"])
    if st == "error" or age < config.UNKNOWN_SETTLE_SECONDS:
        return await _apply_payment(o, "unknown", "PAYMENT_UNKNOWN")
    # Provider has had long enough and has no charge: void the key so it can never be charged later.
    st = await payments.cancel(key)           # cancelled | charged | declined (it may have charged just now)
    return await _apply_payment(o, st if st != "error" else "unknown", "PAYMENT_UNKNOWN")


async def step_paid(o):
    class AllocFailed(Exception):
        pass

    async def work(c):
        if not await c.fetchval("UPDATE orders SET state='CONFIRMED', updated_at=now() WHERE id=$1 AND state='PAID' RETURNING 1", o["id"]):
            raise Lost()
        if not await inventory.commit_allocation(c, o["id"], o["reservation_id"]):
            raise AllocFailed()
    try:
        await db.tx(work)
    except Lost:
        pass
    except AllocFailed:                         # should be impossible (holds are firm); undo the charge anyway
        await payments.refund(str(o["id"]))
        return await _fail(o, "PAID", "ALLOCATION_FAILED")
    return "continue"


STEPS = {"NEW": step_new, "RESERVED": step_reserved, "PAYING": step_paying,
         "PAYMENT_UNKNOWN": step_unknown, "PAID": step_paid}


# ---- driver, response recording, recovery ---------------------------------------------------------
async def _lease(oid, token):
    return await db.pool.fetchval(
        """UPDATE orders SET lease_owner=$2, lease_until = now() + make_interval(secs => $3)
           WHERE id=$1 AND state <> ALL($4::text[]) AND (lease_owner=$2 OR lease_until IS NULL OR lease_until < now())
           RETURNING 1""", oid, token, config.LEASE_SECONDS, list(TERMINAL))


async def drive(oid, token=None):
    token = token or f"{config.REPLICA}:{uuid.uuid4()}"
    if not await _lease(oid, token):
        return
    try:
        for _ in range(12):
            o = await db.pool.fetchrow("SELECT * FROM orders WHERE id=$1", oid)
            if o["state"] in TERMINAL:
                break
            if await STEPS[o["state"]](o) == "park":
                break
    except Exception:
        log.exception("saga step failed for %s; recovery will retry", oid)
    finally:
        await db.pool.execute("UPDATE orders SET lease_until=NULL WHERE id=$1 AND lease_owner=$2", oid, token)
        await settle(oid)


async def settle(oid):
    """Record the FIRST client-visible response once (terminal, or PAYMENT_UNKNOWN). Replays return it verbatim."""
    o = await db.pool.fetchrow("SELECT state, reservation_id, idempotency_key FROM orders WHERE id=$1", oid)
    if o is None or (o["state"] not in TERMINAL and o["state"] != "PAYMENT_UNKNOWN"):
        return
    body = {"order_id": str(oid), "status": o["state"]}
    if o["reservation_id"]:
        body["reservation_id"] = str(o["reservation_id"])
    if o["state"] == "CONFIRMED":
        ship = {}
        for r in await db.pool.fetch("SELECT s.id, s.node, s.distance_m, l.sku, l.qty FROM shipments s "
                                     "JOIN shipment_lines l ON l.shipment_id = s.id WHERE s.order_id=$1 ORDER BY s.id, l.sku", oid):
            ship.setdefault((r["id"], r["node"], r["distance_m"]), {})[r["sku"]] = r["qty"]
        body["shipments"] = [{"node": k[1], "distance_m": k[2], "lines": v} for k, v in ship.items()]
    elif o["state"] != "PAYMENT_UNKNOWN":
        body["error"] = o["state"]
    await db.pool.execute("UPDATE idempotency SET resp_status=$2, resp_body=$3 WHERE key=$1 AND resp_status IS NULL",
                          o["idempotency_key"], HTTP[o["state"]], body)


async def await_response(key, oid, timeout=30.0):
    loop = asyncio.get_running_loop()
    end, delay = loop.time() + timeout, 0.03
    while True:
        await settle(oid)
        r = await db.pool.fetchrow("SELECT resp_status, resp_body FROM idempotency WHERE key=$1", key)
        if r and r["resp_status"] is not None:
            return r["resp_status"], r["resp_body"]
        if loop.time() > end:
            return 202, {"order_id": str(oid), "status": "IN_PROGRESS"}
        await asyncio.sleep(delay)
        delay = min(delay * 1.5, 0.25)


async def recovery_loop():
    """Runs on every replica. Resumes orphaned sagas (expired lease) and due PAYMENT_UNKNOWN reconciliations."""
    sem = asyncio.Semaphore(16)

    async def one(oid):
        async with sem:
            await drive(oid)
    while True:
        try:
            ids = await db.pool.fetch(
                """SELECT id FROM orders WHERE state <> ALL($1::text[]) AND next_attempt_at <= now()
                   AND (lease_until IS NULL OR lease_until < now()) ORDER BY next_attempt_at LIMIT 100""", list(TERMINAL))
            await asyncio.gather(*(one(r["id"]) for r in ids))
        except Exception:
            log.exception("recovery loop")
        await asyncio.sleep(1 + random.random() * 0.5)


async def sweep_loop():
    """Expired holds return to stock with no API call."""
    while True:
        try:
            await inventory.sweep_expired(db.tx, db.pool)
        except Exception:
            log.exception("sweeper")
        await asyncio.sleep(0.5 + random.random() * 0.5)
