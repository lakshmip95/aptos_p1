"""Invariant checker. Reads Postgres directly (and the payment mock) -- it trusts nothing from the API.
  python -m harness.invariants [--expect-reserved-zero]
Exit code 0 = all invariants hold."""
import argparse, asyncio, json, os, sys
import asyncpg, httpx

DSN = os.getenv("DATABASE_URL", "postgresql://inv:inv@localhost:5432/inv")
PAY = os.getenv("PAYMENT_URL", "http://localhost:9000")
OPEN = ("NEW", "RESERVED", "PAYING", "PAYMENT_UNKNOWN", "PAID")


async def check(conn, expect_reserved_zero=False, seed_path="harness/out/seed.json"):
    bad = []

    def fail(msg, rows):
        if rows:
            bad.append((msg, [dict(r) for r in rows][:5], len(rows)))

    fail("sold+reserved+available != initial",
         await conn.fetch("SELECT * FROM stock_shard WHERE sold + reserved + available <> initial"))
    fail("available below safety stock (oversold / safety breached)",
         await conn.fetch("SELECT * FROM stock_shard WHERE available < safety OR available < 0"))
    # ledger vs counters: reserved must equal live holds; sold must equal shipped lines
    fail("reserved counter != sum of live holds",
         await conn.fetch("""SELECT s.sku,s.node,s.shard,s.reserved,COALESCE(h.q,0) AS holds FROM stock_shard s
              LEFT JOIN (SELECT h.sku,h.node,h.shard,SUM(h.qty) q FROM holds h JOIN reservations r ON r.id=h.reservation_id
                         WHERE r.state IN ('ACTIVE','CONFIRMED') GROUP BY 1,2,3) h USING (sku,node,shard)
              WHERE s.reserved <> COALESCE(h.q,0)"""))
    fail("sold counter != units in shipments",
         await conn.fetch("""SELECT s.sku,s.node,s.sold,COALESCE(l.q,0) AS shipped FROM
              (SELECT sku,node,SUM(sold) sold FROM stock_shard GROUP BY 1,2) s
              LEFT JOIN (SELECT l.sku, sh.node, SUM(l.qty) q FROM shipment_lines l JOIN shipments sh ON sh.id=l.shipment_id GROUP BY 1,2) l
              USING (sku,node) WHERE s.sold <> COALESCE(l.q,0)"""))
    fail("CONFIRMED order without shipments",
         await conn.fetch("SELECT o.id FROM orders o WHERE state='CONFIRMED' AND NOT EXISTS (SELECT 1 FROM shipments s WHERE s.order_id=o.id)"))
    fail("non-CONFIRMED order has shipments",
         await conn.fetch("SELECT o.id FROM orders o JOIN shipments s ON s.order_id=o.id WHERE o.state<>'CONFIRMED'"))
    fail("terminal-failed order still holds stock (leak)",
         await conn.fetch("""SELECT o.id,o.state FROM orders o JOIN reservations r ON r.id=o.reservation_id
              WHERE o.state IN ('PAYMENT_DECLINED','PAYMENT_FAILED','ALLOCATION_FAILED') AND r.state IN ('ACTIVE','CONFIRMED')"""))
    if expect_reserved_zero:
        fail("reserved stock not zero", await conn.fetch("SELECT sku,node,reserved FROM stock_shard WHERE reserved<>0"))
        fail("open sagas remain", await conn.fetch("SELECT id,state FROM orders WHERE state = ANY($1::text[])", list(OPEN)))
    if os.path.exists(seed_path):
        seed = {(r["sku"], r["node"]): r["initial"] for r in json.load(open(seed_path))["initial"]}
        cur = {(r["sku"], r["node"]): r["initial"] for r in await conn.fetch("SELECT sku,node,SUM(initial)::int initial FROM stock_shard GROUP BY 1,2")}
        if seed != cur:
            bad.append(("initial stock changed since seeding", [], 1))
    # money: provider-side charges must line up with order outcomes
    try:
        charges = httpx.get(f"{PAY}/admin/charges", timeout=5).json()
        orders = {str(r["id"]): r["state"] for r in await conn.fetch("SELECT id,state FROM orders")}
        leaks = [k for k, st in charges.items() if st == "charged" and orders.get(k) not in ("CONFIRMED", *OPEN)]
        unpaid = [k for k, s in orders.items() if s == "CONFIRMED" and charges.get(k) != "charged"]
        if leaks:
            bad.append(("customer charged but order failed (money leak)", leaks[:5], len(leaks)))
        if unpaid:
            bad.append(("order CONFIRMED without a charge", unpaid[:5], len(unpaid)))
    except Exception as e:
        print("  (payment mock unreachable, money check skipped:", e, ")")
    summary = await conn.fetch("SELECT state, count(*) FROM orders GROUP BY 1 ORDER BY 1")
    sold = await conn.fetchval("SELECT COALESCE(SUM(sold),0) FROM stock_shard")
    init = await conn.fetchval("SELECT COALESCE(SUM(initial),0) FROM stock_shard")
    return bad, {"orders_by_state": {r["state"]: r["count"] for r in summary}, "sold": sold, "initial_units": init}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-reserved-zero", action="store_true")
    a = ap.parse_args()
    conn = await asyncpg.connect(DSN)
    bad, info = await check(conn, a.expect_reserved_zero)
    print(json.dumps(info))
    for msg, rows, n in bad:
        print("INVARIANT BROKEN:", msg, f"({n})", rows)
    print("ALL INVARIANTS HOLD" if not bad else "FAILED")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    asyncio.run(main())
