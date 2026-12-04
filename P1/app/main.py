import asyncio, hashlib, json, logging, os, uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from . import config, db, inventory, saga

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app):
    await db.init(config.DSN, os.path.join(os.path.dirname(__file__), "schema.sql"))
    tasks = [asyncio.create_task(saga.recovery_loop()), asyncio.create_task(saga.sweep_loop())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan)


def _hash(scope, body):
    return hashlib.sha256((scope + json.dumps(body, sort_keys=True)).encode()).hexdigest()


def _need_key(k):
    if not k:
        raise HTTPException(400, "Idempotency-Key header is required")
    return k


def _lines(body):
    ls = body.get("lines")
    if not isinstance(ls, list) or not ls or any(not isinstance(l, dict) or "sku" not in l or not isinstance(l.get("qty"), int) or l["qty"] < 1 for l in ls):
        raise HTTPException(400, "lines: [{sku, qty>=1}] required")
    return ls


@app.get("/health")
async def health():
    await db.pool.fetchval("SELECT 1")
    return {"ok": True, "replica": config.REPLICA}


@app.post("/reservations")
async def post_reservation(request: Request, idempotency_key: str = Header(None, alias="Idempotency-Key")):
    key, body = _need_key(idempotency_key), await request.json()
    lines = _lines(body)
    ttl = min(float(body.get("ttl_seconds", config.RESERVATION_TTL)), config.RESERVATION_TTL)  # tests may only shorten
    rid = uuid.uuid5(saga.NS, "reservation:" + key)
    code, out = await db.tx(inventory.reserve_idempotent, key, _hash("reservation", body), rid, lines,
                            body.get("destination") or config.DEFAULT_DEST, body.get("customer_id"), ttl)
    return JSONResponse(out, status_code=code)


@app.get("/reservations/{rid}")
async def get_reservation(rid: uuid.UUID):
    r = await db.pool.fetchrow("SELECT id, state, expires_at, lines, plan FROM reservations WHERE id=$1", rid)
    if not r:
        raise HTTPException(404)
    return {"reservation_id": str(r["id"]), "state": r["state"], "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
            "lines": r["lines"], "plan": r["plan"]}


@app.post("/checkout")
async def post_checkout(request: Request, idempotency_key: str = Header(None, alias="Idempotency-Key")):
    key, body = _need_key(idempotency_key), await request.json()
    if not body.get("reservation_id"):
        _lines(body)
    token = f"{config.REPLICA}:{uuid.uuid4()}"
    oid, created = await db.tx(saga.begin, key, _hash("checkout", body), body, token)
    if created:
        await saga.drive(oid, token)                     # first caller drives inline; others just wait
    code, out = await saga.await_response(key, oid)
    return JSONResponse(out, status_code=code)


@app.get("/orders/{oid}")
async def get_order(oid: uuid.UUID):
    r = await db.pool.fetchrow("SELECT id, state, reservation_id, amount_minor FROM orders WHERE id=$1", oid)
    if not r:
        raise HTTPException(404)
    return {"order_id": str(r["id"]), "status": r["state"], "amount_minor": r["amount_minor"],
            "reservation_id": str(r["reservation_id"]) if r["reservation_id"] else None}


@app.get("/orders/{oid}/allocation/explain")
async def explain_order(oid: uuid.UUID):
    r = await db.pool.fetchrow("SELECT r.explanation FROM orders o JOIN reservations r ON r.id = o.reservation_id WHERE o.id=$1", oid)
    if not r:
        raise HTTPException(404)
    return r["explanation"]


@app.get("/reservations/{rid}/explain")
async def explain_reservation(rid: uuid.UUID):
    r = await db.pool.fetchrow("SELECT explanation FROM reservations WHERE id=$1", rid)
    if not r:
        raise HTTPException(404)
    return r["explanation"]
