"""Data generator. 5 warehouses + 200 stores around Bengaluru, 50 SKUs, ~1,200 units in total.
  python -m harness.seed [--dsn ...] [--units 1200] [--hot-skus 0 --hot-shards 1] [--reset]
Writes harness/out/seed.json (expected initial totals) for the invariant checker."""
import argparse, asyncio, json, os, random
import asyncpg
import httpx

DSN = os.getenv("DATABASE_URL", "postgresql://inv:inv@localhost:5432/inv")
PAY = os.getenv("PAYMENT_URL", "http://localhost:9000")

async def seed(conn, units=1200, n_skus=50, hot_skus=0, hot_shards=1, hot_units=0, rnd_seed=42, reset=True):
    rnd = random.Random(rnd_seed)
    if reset:
        await conn.execute("TRUNCATE shipment_lines, shipments, orders, holds, reservations, idempotency, "
                           "stock_shard, skus, nodes RESTART IDENTITY CASCADE")
        try:
            httpx.post(f"{PAY}/admin/reset", timeout=5)   # provider must forget charges for orders we just deleted
        except Exception as e:
            print("warning: could not reset payment mock:", e)
    nodes = [(f"W{i}", "warehouse", 12.97 + rnd.uniform(-1.2, 1.2), 77.59 + rnd.uniform(-1.2, 1.2)) for i in range(1, 6)]
    nodes += [(f"S{i}", "store", 12.97 + rnd.uniform(-0.5, 0.5), 77.59 + rnd.uniform(-0.5, 0.5)) for i in range(1, 201)]
    await conn.executemany("INSERT INTO nodes VALUES($1,$2,$3,$4)", nodes)
    skus = [(f"SKU-{i:03d}", rnd.randint(500, 9999)) for i in range(1, n_skus + 1)]
    await conn.executemany("INSERT INTO skus VALUES($1,$2)", skus)
    ids = [n[0] for n in nodes]
    per_sku = max(2, units // n_skus)
    total, rows = 0, []
    for idx, (sku, _) in enumerate(skus):
        hot = idx < hot_skus
        holders = ["W1"] if hot else rnd.sample(ids, rnd.randint(2, 6))
        remaining = hot_units if hot else per_sku
        for j, node in enumerate(holders):
            q = remaining if j == len(holders) - 1 else rnd.randint(0, remaining)
            remaining -= q
            if q == 0:
                continue
            safety = rnd.choice([0, 1, 1, 2]) if node.startswith("S") and q >= 2 else 0
            shards = max(1, min(hot_shards if hot else 1, q // 8))
            base, extra = divmod(q, shards)
            for sh in range(shards):
                init = base + (extra if sh == 0 else 0)
                rows.append((sku, node, sh, init, init, 0, 0, safety if sh == 0 else 0))
            total += q
    await conn.executemany("INSERT INTO stock_shard(sku,node,shard,initial,available,reserved,sold,safety) "
                           "VALUES($1,$2,$3,$4,$5,$6,$7,$8)", rows)
    return {"units": total, "skus": [s[0] for s in skus]}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=DSN)
    ap.add_argument("--units", type=int, default=1200)
    ap.add_argument("--hot-skus", type=int, default=0)
    ap.add_argument("--hot-shards", type=int, default=1)
    ap.add_argument("--hot-units", type=int, default=0)
    a = ap.parse_args()
    conn = await asyncpg.connect(a.dsn)
    info = await seed(conn, a.units, hot_skus=a.hot_skus, hot_shards=a.hot_shards, hot_units=a.hot_units)
    snap = [dict(r) for r in await conn.fetch("SELECT sku, node, SUM(initial)::int AS initial FROM stock_shard GROUP BY sku, node")]
    os.makedirs("harness/out", exist_ok=True)
    json.dump({"info": info, "initial": snap}, open("harness/out/seed.json", "w"))
    print(f"seeded {info['units']} units across {len(info['skus'])} SKUs")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
