"""Mock payment provider: idempotent on key, supports query / cancel(void) / refund.
Timeout cases sleep 6 s (client gives up at 2 s) and become visible to GET only after 3 s."""
import asyncio, time
from fastapi import FastAPI
from .outcome import outcome

app = FastAPI()
state: dict = {}          # key -> {"status": charged|declined|lost|cancelled|refunded, "visible_at": ts}
HIDDEN_FOR = 3.0


def _view(key):
    s = state.get(key)
    if s is None:
        return "not_found"
    if s["status"] in ("charged", "lost") and time.time() < s.get("visible_at", 0):
        return "processing"
    return {"lost": "not_found", "refunded": "charged"}.get(s["status"], s["status"])


@app.post("/charges")
async def charge(b: dict):
    key = b["key"]
    if key in state:
        return {"status": _view(key) if _view(key) != "processing" else "processing"}
    o = outcome(key)
    if o == "declined":
        state[key] = {"status": "declined"}
    elif o == "charged":
        state[key] = {"status": "charged"}
    else:
        state[key] = {"status": "charged" if o == "timeout_charged" else "lost", "visible_at": time.time() + HIDDEN_FOR}
        await asyncio.sleep(6)
    return {"status": _view(key)}


@app.get("/charges/{key}")
async def query(key: str):
    return {"status": _view(key)}


@app.post("/charges/{key}/cancel")
async def cancel(key: str):
    s = state.get(key)
    if s and s["status"] in ("charged", "declined"):
        return {"status": s["status"]}          # provider truth wins: it already charged
    state[key] = {"status": "cancelled"}
    return {"status": "cancelled"}


@app.post("/charges/{key}/refund")
async def refund(key: str):
    if key in state and state[key]["status"] == "charged":
        state[key]["status"] = "refunded"
    return {"status": "refunded"}


@app.get("/admin/charges")
async def admin():
    return {k: v["status"] for k, v in state.items()}

@app.post("/admin/reset")
async def reset():
    state.clear()
    return {"ok": True}
