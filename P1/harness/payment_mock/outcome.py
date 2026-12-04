"""Deterministic outcome per payment key: 15% decline, 5% timeout (half of those were really charged)."""
import hashlib


def outcome(key: str) -> str:
    b = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) / 2 ** 32
    if b < 0.15:
        return "declined"
    if b < 0.20:
        lucky = int(hashlib.sha256((key + "x").encode()).hexdigest()[:2], 16) % 2
        return "timeout_charged" if lucky else "timeout_lost"
    return "charged"
