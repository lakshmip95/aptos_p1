"""Level-3 evidence: throughput on ONE hot (sku,node) with 1 shard vs N shards.
Needs the compose stack up.   python -m harness.bench_hotsku --shards 1 16"""
import argparse, asyncio, time, uuid
import asyncpg, httpx
from harness.seed import seed, DSN


async def run(base, n, conc):
    sem = asyncio.Semaphore(conc)
    ok = 0
    async with httpx.AsyncClient(base_url=base, timeout=60, limits=httpx.Limits(max_connections=conc * 2)) as cl:
        async def one(i):
            nonlocal ok
            async with sem:
                r = await cl.post("/reservations", json={"lines": [{"sku": "SKU-001", "qty": 1}], "ttl_seconds": 30},
                                  headers={"Idempotency-Key": f"hot-{uuid.uuid4()}"})
                ok += r.status_code == 201
        t = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(n)))
        return n / (time.perf_counter() - t), ok


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8080")
    ap.add_argument("--shards", type=int, nargs="+", default=[1, 16])
    ap.add_argument("--n", type=int, default=4000)
    ap.add_argument("--conc", type=int, default=200)
    a = ap.parse_args()
    for sh in a.shards:
        conn = await asyncpg.connect(DSN)
        await seed(conn, hot_skus=1, hot_shards=sh, hot_units=100_000)
        await conn.close()
        rps, ok = await run(a.base, a.n, a.conc)
        print(f"shards={sh:>3}  {rps:8.0f} reservations/s  ({ok}/{a.n} ok)")


if __name__ == "__main__":
    asyncio.run(main())
