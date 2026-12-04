"""Tests aimed at the hard core. Need the stack running:  docker compose up -d --build && pytest tests/test_integration.py
Each test creates its own private SKUs/nodes (prefix T<n>-) so it never depends on the load-test seed."""
import asyncio, itertools, os, time, uuid
import asyncpg, httpx
from harness.payment_mock.outcome import outcome
from app.saga import order_id_for

BASE = os.getenv("BASE_URL", "http://localhost:8080")
DSN = os.getenv("DATABASE_URL", "postgresql://inv:inv@localhost:5432/inv")
_c = itertools.count()


def db(coro):
    async def run():
        conn = await asyncpg.connect(DSN)
        try:
            return await coro(conn)
        finally:
            await conn.close()
    return asyncio.run(run())


def make_stock(spec, price=1000):
    """spec: {(sku, node): (initial, safety)}; nodes are placed 10 km apart on a line."""
    async def go(c):
        for i, node in enumerate(sorted({n for _, n in spec})):
            await c.execute("INSERT INTO nodes VALUES($1,'store',$2,$3) ON CONFLICT DO NOTHING", node, 12.97, 77.59 + 0.09 * (i + 1))
        for sku in {s for s, _ in spec}:
            await c.execute("INSERT INTO skus VALUES($1,$2) ON CONFLICT DO NOTHING", sku, price)
        for (sku, node), (init, safety) in spec.items():
            await c.execute("INSERT INTO stock_shard VALUES($1,$2,0,$3,$3,0,0,$4)", sku, node, init, safety)
    db(go)


def stock(sku):
    async def go(c):
        return dict(await c.fetchrow("SELECT SUM(available)::int a, SUM(reserved)::int r, SUM(sold)::int s FROM stock_shard WHERE sku=$1", sku))
    return db(go)


def uid(p="k"):
    return f"{p}-{uuid.uuid4()}"


def new_sku():
    n = next(_c); return f"T{os.getpid()}{n}-{uuid.uuid4().hex[:6]}"


def reserve(cl, sku, qty=1, ttl=None, key=None):
    body = {"lines": [{"sku": sku, "qty": qty}]}
    if ttl: body["ttl_seconds"] = ttl
    return cl.post("/reservations", json=body, headers={"Idempotency-Key": key or uid()})


def pick_key(want):                       # find an idempotency key whose payment outcome is `want`
    for i in itertools.count():
        k = f"pk-{uuid.uuid4().hex[:8]}-{i}"
        if outcome(str(order_id_for(k))) == want:
            return k


def test_hold_then_expiry_without_any_api_call():
    sku, node = new_sku(), "TN-a" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (10, 0)})
    with httpx.Client(base_url=BASE) as cl:
        assert reserve(cl, sku, 3, ttl=2).status_code == 201
    assert stock(sku) == {"a": 7, "r": 3, "s": 0}
    time.sleep(4)
    assert stock(sku) == {"a": 10, "r": 0, "s": 0}


def test_last_unit_race_exactly_one_wins():
    sku, node = new_sku(), "TN-b" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (1, 0)})

    async def go():
        async with httpx.AsyncClient(base_url=BASE, timeout=60) as cl:
            return await asyncio.gather(*(cl.post("/checkout", json={"lines": [{"sku": sku, "qty": 1}]},
                                                  headers={"Idempotency-Key": pick_key("charged")}) for _ in range(30)))
    rs = asyncio.run(go())
    codes = sorted(r.status_code for r in rs)
    assert codes.count(201) == 1 and codes.count(409) == 29, codes
    assert stock(sku) == {"a": 0, "r": 0, "s": 1}


def test_safety_stock_is_never_sold():
    sku, node = new_sku(), "TN-c" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (3, 2)})
    with httpx.Client(base_url=BASE) as cl:
        assert reserve(cl, sku, 2).status_code == 409
        assert reserve(cl, sku, 1).status_code == 201
        assert reserve(cl, sku, 1).status_code == 409


def test_fewest_shipments_beats_nearest_per_line():
    a, b, c = new_sku(), new_sku(), new_sku()
    t = uuid.uuid4().hex[:4]
    n1, n2, n3 = f"TN-d1{t}", f"TN-d2{t}", f"TN-d3{t}"       # placed 10/20/30 km east
    make_stock({(a, n1): (5, 0), (b, n1): (5, 0), (c, n2): (5, 0), (a, n3): (5, 0), (b, n3): (5, 0), (c, n3): (5, 0)})
    with httpx.Client(base_url=BASE) as cl:
        r = cl.post("/reservations", json={"lines": [{"sku": a, "qty": 1}, {"sku": b, "qty": 1}, {"sku": c, "qty": 1}]},
                    headers={"Idempotency-Key": uid()})
        assert r.status_code == 201 and r.json()["shipments"] == 1
        ex = cl.get(f"/reservations/{r.json()['reservation_id']}/explain").json()
        assert ex["baseline_nearest_per_line"]["shipments"] == 2 and ex["proven_optimal"]


def test_idempotent_replay_while_first_call_is_running():
    sku, node = new_sku(), "TN-e" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (5, 0)})
    key = pick_key("timeout_charged")          # slow path (payment times out) => first call is still running during the replays

    async def go():
        async with httpx.AsyncClient(base_url=BASE, timeout=60) as cl:
            return await asyncio.gather(*(cl.post("/checkout", json={"lines": [{"sku": sku, "qty": 1}]},
                                                  headers={"Idempotency-Key": key}) for _ in range(8)))
    rs = asyncio.run(go())
    assert len({(r.status_code, r.json()["order_id"]) for r in rs}) == 1
    assert db(lambda c: c.fetchval("SELECT count(*) FROM orders WHERE idempotency_key=$1", key)) == 1


def test_payment_declined_releases_everything():
    sku, node = new_sku(), "TN-f" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (4, 0)})
    with httpx.Client(base_url=BASE, timeout=30) as cl:
        r = cl.post("/checkout", json={"lines": [{"sku": sku, "qty": 2}]}, headers={"Idempotency-Key": pick_key("declined")})
    assert r.status_code == 402 and r.json()["status"] == "PAYMENT_DECLINED"
    assert stock(sku) == {"a": 4, "r": 0, "s": 0}


def _wait_order(oid, states, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        st = httpx.get(f"{BASE}/orders/{oid}").json()["status"]
        if st in states:
            return st
        time.sleep(1)
    raise AssertionError(f"order stuck in {st}")


def test_payment_unknown_but_charged_continues_to_allocation():
    sku, node = new_sku(), "TN-g" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (4, 0)})
    with httpx.Client(base_url=BASE, timeout=30) as cl:
        r = cl.post("/checkout", json={"lines": [{"sku": sku, "qty": 1}]}, headers={"Idempotency-Key": pick_key("timeout_charged")})
    assert r.status_code == 202 and r.json()["status"] == "PAYMENT_UNKNOWN"
    assert stock(sku)["r"] == 1                                   # hold kept while unknown
    assert _wait_order(r.json()["order_id"], {"CONFIRMED"}) == "CONFIRMED"
    assert stock(sku) == {"a": 3, "r": 0, "s": 1}


def test_payment_unknown_not_charged_releases_and_fails():
    sku, node = new_sku(), "TN-h" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (4, 0)})
    with httpx.Client(base_url=BASE, timeout=30) as cl:
        r = cl.post("/checkout", json={"lines": [{"sku": sku, "qty": 1}]}, headers={"Idempotency-Key": pick_key("timeout_lost")})
    assert r.status_code == 202
    assert _wait_order(r.json()["order_id"], {"PAYMENT_FAILED"}) == "PAYMENT_FAILED"
    assert stock(sku) == {"a": 4, "r": 0, "s": 0}


def test_concurrent_reservations_never_oversell_and_invariants_hold():
    sku, node = new_sku(), "TN-i" + uuid.uuid4().hex[:4]
    make_stock({(sku, node): (25, 0)})

    async def go():
        async with httpx.AsyncClient(base_url=BASE, timeout=60) as cl:
            return await asyncio.gather(*(cl.post("/reservations", json={"lines": [{"sku": sku, "qty": 1}], "ttl_seconds": 60},
                                                  headers={"Idempotency-Key": uid()}) for _ in range(200)))
    codes = [r.status_code for r in asyncio.run(go())]
    assert codes.count(201) == 25 and codes.count(409) == 175
    assert stock(sku) == {"a": 0, "r": 25, "s": 0}
