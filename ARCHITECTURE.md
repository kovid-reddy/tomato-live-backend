# Tomato Live — Architecture

## System Overview

```text
Client / Eval Harness
        │
        ▼  (HTTPS + Bearer JWT / X-Signature HMAC)
┌─────────────────────────────────────────────────┐
│              FastAPI Application                │
│  tomato/api.py   tomato/auth.py                 │
│  - JWT & Role Enforcement                       │
│  - Raw-Body HMAC Webhook + Replay Protection    │
│  - SSE Live Tracking (/api/orders/{id}/track)   │
│  - Support Tool Dispatcher (/api/support/ask)   │
└───────────────┬─────────────────┬───────────────┘
                │                 │
                ▼                 ▼
     ┌──────────────────┐  ┌──────────────────┐
     │  SQLite (WAL)    │  │  Async Dispatch  │
     │  tomato/store.py │  │  Worker          │
     │  - orders/events │  │  tomato/dispatch │
     │  - offers/jobs   │  │  - 250ms poll    │
     │  - payments      │  │  - 30s expiry    │
     │  - rider_geo     │  │  - offline sweep │
     │    (RTree index) │  └──────────────────┘
     └──────────────────┘
```

## Data Model (SQLite WAL + RTree)

* **`actors`**: Registered actor IDs and roles (`customer`, `restaurant`, `rider`, `admin`).
* **`riders`**: Capacity, latest coordinates, last-seen timestamp, and online status.
* **`rider_geo` (RTree virtual table)**: Spatial index enabling fast bounding-box lookups for riders within `5.0 km` of a restaurant pickup point.
* **`orders`**: Order state machine (`PLACED` → `ACCEPTED` → `READY` → `PICKED_UP` → `DELIVERED`, or `CANCELLED`), idempotency key (`idem` UNIQUE), canonical request payload, payment flag, and assigned `rider_id`, `customer_id`, `restaurant_id`.
* **`offers`**: Pending, accepted, expired, and cancelled dispatch offers. Enforces a partial unique index `one_pending_offer` on `offers(order_id) WHERE state='pending'`.
* **`jobs`**: Persistent dispatch queue storing due timestamps for `READY` orders awaiting a rider.
* **`events`**: Append-only, autoincrementing event log powering resumable Server-Sent Events (`Last-Event-ID`).
* **`payments`**: Processed payment webhook event IDs (`event_id` PRIMARY KEY) for idempotent deduplication.

## Concurrency & Double-Assignment Prevention

* **Atomic writes**: Every state mutation runs inside `BEGIN IMMEDIATE` transactions with SQLite WAL mode and `PRAGMA foreign_keys=ON`.
* **Single pending offer per order**: Enforced at the database layer by the partial unique index `one_pending_offer`.
* **Offer acceptance locking**: `dispatch.accept()` atomically checks offer state, expiration, rider online freshness, rider active capacity, and `order.rider_id IS NULL` before assigning the order and deleting its dispatch job.
* **Idempotency**: `POST /api/orders` rejects conflicting payloads reusing an `Idempotency-Key` with `409 Conflict` and replays identical responses cleanly.

## Security & Webhooks

* **Authentication**: HS256 JWT tokens verified via `PyJWT` (`Authorization: Bearer <token>` or `?token=` query parameter for SSE clients).
* **Authorization**: Per-endpoint role and resource-ownership checks across `customer`, `restaurant`, `rider`, and `admin`.
* **Payment Webhook Verification**: Reads raw request bytes before JSON parsing, verifies `X-Signature: t=<unix>,v1=<hmac_sha256>` with `hmac.compare_digest`, rejects timestamps outside ±300 seconds, and deduplicates events via the `payments` table.

## Trade-offs

* **SQLite WAL + RTree vs. Postgres + Redis**: Chosen for zero external infrastructure, single-container deployment on Render, and deterministic ACID guarantees for dispatch locking. Scaling beyond a single instance would move state to PostgreSQL (with PostGIS) and the dispatch queue/geo-index to Redis.
* **Local Support Dispatcher**: `support.ask()` uses deterministic tool calls (`get_order`, `classify_delay`) grounded in live database state rather than hallucinating statuses.