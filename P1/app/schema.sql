CREATE TABLE IF NOT EXISTS nodes(
  id text PRIMARY KEY, kind text NOT NULL, lat double precision NOT NULL, lon double precision NOT NULL);
CREATE TABLE IF NOT EXISTS skus(
  id text PRIMARY KEY, price_minor bigint NOT NULL CHECK (price_minor >= 0));

-- One row per (sku,node,shard). shard count > 1 only for hot SKUs (Level 3).
-- The CHECKs make the invariants impossible to violate, whatever the application does:
--   sold + reserved + available = initial,  available >= safety (online floor).
CREATE TABLE IF NOT EXISTS stock_shard(
  sku text NOT NULL REFERENCES skus(id), node text NOT NULL REFERENCES nodes(id), shard int NOT NULL,
  initial int NOT NULL CHECK (initial >= 0),
  available int NOT NULL, reserved int NOT NULL CHECK (reserved >= 0), sold int NOT NULL CHECK (sold >= 0),
  safety int NOT NULL DEFAULT 0 CHECK (safety >= 0),
  PRIMARY KEY (sku, node, shard),
  CHECK (available >= safety),
  CHECK (available + reserved + sold = initial));

CREATE TABLE IF NOT EXISTS reservations(
  id uuid PRIMARY KEY, customer_id text, state text NOT NULL,   -- ACTIVE|CONFIRMED|ALLOCATED|RELEASED|EXPIRED
  destination jsonb, lines jsonb, plan jsonb, explanation jsonb,
  expires_at timestamptz, order_id uuid, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS reservations_expiry ON reservations(expires_at) WHERE state = 'ACTIVE';

CREATE TABLE IF NOT EXISTS holds(
  reservation_id uuid NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
  sku text NOT NULL, node text NOT NULL, shard int NOT NULL, qty int NOT NULL CHECK (qty > 0),
  PRIMARY KEY (reservation_id, sku, node, shard));

CREATE TABLE IF NOT EXISTS idempotency(
  key text PRIMARY KEY, scope text NOT NULL, request_hash text NOT NULL, resource_id uuid NOT NULL,
  resp_status int, resp_body jsonb, created_at timestamptz NOT NULL DEFAULT now());

-- The persisted saga. `state` is the step; every transition is a compare-and-set on it.
CREATE TABLE IF NOT EXISTS orders(
  id uuid PRIMARY KEY, idempotency_key text NOT NULL UNIQUE, customer_id text, state text NOT NULL,
  reservation_id uuid, cart jsonb, amount_minor bigint,
  lease_owner text, lease_until timestamptz,
  next_attempt_at timestamptz NOT NULL DEFAULT now(), unknown_since timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS orders_open ON orders(next_attempt_at)
  WHERE state NOT IN ('CONFIRMED','PAYMENT_DECLINED','PAYMENT_FAILED','OUT_OF_STOCK','RESERVATION_EXPIRED','ALLOCATION_FAILED');

CREATE TABLE IF NOT EXISTS shipments(
  id bigserial PRIMARY KEY, order_id uuid NOT NULL REFERENCES orders(id), node text NOT NULL, distance_m int NOT NULL);
CREATE TABLE IF NOT EXISTS shipment_lines(
  shipment_id bigint NOT NULL REFERENCES shipments(id), sku text NOT NULL, qty int NOT NULL CHECK (qty > 0),
  PRIMARY KEY (shipment_id, sku));
