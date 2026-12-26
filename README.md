# Tomato Live Backend

Real-time food order dispatch, tracking, and webhook backend built with FastAPI and SQLite (WAL + RTree).

* **Live API:** `https://tomato-live-backend-3z4z.onrender.com`
* **API Docs:** `https://tomato-live-backend-3z4z.onrender.com/docs`

## Features

* JWT authentication and role-based access control (`customer`, `restaurant`, `rider`, `admin`)
* Idempotent order creation and strict state machine enforcement
* Raw-body HMAC-SHA256 payment webhook verification with timestamp skew check and event deduplication
* Spatial rider lookup using SQLite RTree (`5.0 km` radius)
* Background async dispatch worker with 30s offer expiration, capacity checks, and offline sweeping
* Resumable live order tracking via Server-Sent Events (`GET /api/orders/{order_id}/track`)
* Tool-grounded support endpoint (`POST /api/support/ask`) and delay summary (`GET /api/ops/delays`)
* Evaluation actor provisioning hook (`POST /api/eval/actors`) gated behind `ENABLE_EVAL_HOOK=true`

## Environment Variables

See `.env.example`:

* `TOMATO_DB`: Path to SQLite database file (default: `tomato.db`)
* `JWT_SECRET`: Secret key for HS256 JWT signing and verification (use ≥32 bytes in production)
* `PAYMENT_WEBHOOK_SECRET`: Shared HMAC secret for `POST /api/payments/webhook`
* `ENABLE_EVAL_HOOK`: Set to `true` to enable `POST /api/eval/actors`

## Local Setup & Tests

```bash
pip install -r requirements.txt
uvicorn tomato.api:app --reload
```

Run the test suite:

```bash
python -m unittest discover -s tests -v
```

All 8 tests cover idempotency, state transitions, concurrent dispatch/accept locking, offer expiration, offline detection, HTTP contracts, JWT auth/roles, eval actor hooks, and webhook signature/replay verification.

## AI Usage Log

* Used AI coding assistance to accelerate boilerplate implementation of FastAPI auth/role checks, HMAC webhook verification, unit tests, and architecture documentation.
* All endpoints, concurrency invariants, and live deployment behavior were verified locally via `unittest` and against the live Render deployment.

## Bonus Features

Dispatch can batch two orders when their pickups are within 1.5 km and the
shortest pickup-before-dropoff route adds at most 2 km compared with separate
trips. The order and rider-offers responses expose `batched` and `route_stops`
when a pair is proposed or accepted.

Ready orders are prioritized by the local ratio of ready orders to available
online riders. The optional `surge_multiplier` appears in order and offer
responses. It is dispatch metadata and does not change the order total.
