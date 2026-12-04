"""Client for the payment provider. Every call is keyed by the order id, so the provider can
de-duplicate. Network failure / timeout is reported as 'unknown', never as failure."""
import httpx
from . import config

_client = httpx.AsyncClient(base_url=config.PAYMENT_URL, timeout=httpx.Timeout(2.0))


async def _call(method, path, **kw):
    try:
        r = await _client.request(method, path, **kw)
        return r.json().get("status", "error") if r.status_code == 200 else "error"
    except (httpx.TimeoutException, httpx.TransportError):
        return "unknown"


async def charge(key: str, amount_minor: int):          # charged | declined | unknown | cancelled
    return await _call("POST", "/charges", json={"key": key, "amount": amount_minor})


async def query(key: str):                               # charged | declined | not_found | processing | error
    s = await _call("GET", f"/charges/{key}")
    return "error" if s == "unknown" else s


async def cancel(key: str):                              # cancelled | charged | declined | error
    s = await _call("POST", f"/charges/{key}/cancel")
    return "error" if s == "unknown" else s


async def refund(key: str):
    return await _call("POST", f"/charges/{key}/refund")
