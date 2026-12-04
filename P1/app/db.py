import asyncio, json, random
import asyncpg

pool: asyncpg.Pool | None = None
RETRYABLE = (asyncpg.exceptions.DeadlockDetectedError, asyncpg.exceptions.SerializationError)


async def _init_conn(c):
    await c.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def init(dsn: str, schema_path: str):
    global pool
    pool = await asyncpg.create_pool(dsn, min_size=4, max_size=40, init=_init_conn)
    async with pool.acquire() as c:
        # replicas race on startup; serialise schema creation
        await c.execute("SELECT pg_advisory_lock(7001)")
        try:
            await c.execute(open(schema_path).read())
        finally:
            await c.execute("SELECT pg_advisory_unlock(7001)")


async def tx(fn, *a, **kw):
    """Run fn(conn, ...) in one transaction; retry on deadlock / serialization failure."""
    for i in range(8):
        try:
            async with pool.acquire() as c:
                async with c.transaction():
                    return await fn(c, *a, **kw)
        except RETRYABLE:
            await asyncio.sleep(random.uniform(0, 0.02 * (i + 1)))
    raise RuntimeError("transaction retries exhausted")
