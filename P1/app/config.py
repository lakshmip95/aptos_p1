import os, socket

DSN = os.getenv("DATABASE_URL", "postgresql://inv:inv@localhost:5432/inv")
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://localhost:9000")
REPLICA = os.getenv("REPLICA_ID", socket.gethostname())

RESERVATION_TTL = float(os.getenv("RESERVATION_TTL", "300"))   # seconds, spec: 5 minutes
LEASE_SECONDS = float(os.getenv("LEASE_SECONDS", "10"))        # saga driver lease
UNKNOWN_SETTLE_SECONDS = float(os.getenv("UNKNOWN_SETTLE_SECONDS", "12"))  # before we void an unknown charge
RECONCILE_INTERVAL = float(os.getenv("RECONCILE_INTERVAL", "2"))
ALLOC_TIME_MS = int(os.getenv("ALLOC_TIME_MS", "40"))          # search budget per allocation
DEFAULT_DEST = {"lat": 12.9716, "lon": 77.5946}
