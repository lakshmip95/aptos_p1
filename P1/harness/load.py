"""5,000 concurrent checkouts over the seeded SKUs, ~10% duplicated concurrently with the same key,
then replay 500 random keys and compare responses.
  python -m harness.load [--base http://localhost:8080] [--n 5000] [--concurrency 500]"""
import argparse, asyncio, json, os, random, statistics, time, uuid
import asyncpg, httpx

DSN = os.getenv("DATABASE_URL", "postgresql://inv:inv@localhost:5432/inv")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080")
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=500)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rnd = random.Random(a.seed)
    skus = json.load(open("harness/out/seed.json"))["info"]["skus"]
    run = uuid.uuid4().hex[:8]
    carts = {f"load-{run}-{i}": [{"sku": s, "qty": rnd.randint(1, 2)} for s in rnd.sample(skus, rnd.randint(1, 4))] for i in range(a.n)}
    resp, lat, sem = {}, [], asyncio.Semaphore(a.concurrency)
    mismatches = []

    async with httpx.AsyncClient(base_url=a.base, timeout=90, limits=httpx.Limits(max_connections=a.concurrency * 2)) as cl:
        async def post(key):
            r = await cl.post("/checkout", json={"lines": carts[key]}, headers={"Idempotency-Key": key})
            return r.status_code, r.json()

        async def one(key):
            async with sem:
                t = time.perf_counter()
                if rnd.random() < 0.10:                       # concurrent duplicate of the same key
                    x, y = await asyncio.gather(post(key), post(key))
                    if x != y:
                        mismatches.append((key, x, y))
                    out = x
                else:
                    out = await post(key)
                lat.append(time.perf_counter() - t)
                resp[key] = out

        t0 = time.perf_counter()
        await asyncio.gather(*(one(k) for k in carts))
        dur = time.perf_counter() - t0
        hist = {}
        for code, _ in resp.values():
            hist[code] = hist.get(code, 0) + 1
        lat.sort()
        print(f"{a.n} checkouts in {dur:.1f}s ({a.n / dur:.0f}/s) status={hist} p50={lat[len(lat) // 2] * 1000:.0f}ms p95={lat[int(len(lat) * .95)] * 1000:.0f}ms")

        keys = rnd.sample(list(resp), min(500, len(resp)))
        replays = await asyncio.gather(*(post(k) for k in keys))
        bad = [(k, resp[k], r) for k, r in zip(keys, replays) if resp[k] != r]
        mismatches += bad
        conn = await asyncpg.connect(DSN)
        n_orders = await conn.fetchval("SELECT count(*) FROM orders WHERE idempotency_key LIKE $1", f"load-{run}-%")
        await conn.close()
        print(f"replayed {len(keys)} keys: {len(bad)} differing; orders in DB = {n_orders} (unique keys = {len(carts)})")
        assert n_orders == len(carts), "replay/duplicate created extra orders"
    if mismatches:
        print("IDEMPOTENCY MISMATCHES:", mismatches[:3]); raise SystemExit(1)
    print("idempotency OK")


if __name__ == "__main__":
    asyncio.run(main())
