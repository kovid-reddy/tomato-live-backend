# Tomato Live

An order dispatch and tracking prototype using FastAPI and SQLite. The API and
durable queue worker run in one process. **This is an incomplete local prototype.**
Identity, role enforcement, signed payment ingestion and evaluation actor tokens
are not implemented. The payment and evaluation endpoints return 501. Do not
expose this service to users or use it for real orders.

## Run locally

Use Python 3.11 or newer with SQLite RTree support.

```powershell
python -m pip install -r requirements.txt
python -m uvicorn tomato.api:app
```

Open [API docs](http://127.0.0.1:8000/docs). The database defaults to
`tomato.db`. Set `TOMATO_DB` to select another path. The application initializes
the schema on startup.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/orders` | Create with `Idempotency-Key` |
| POST | `/api/orders/{id}/status` | Request a state transition |
| POST | `/api/riders/{id}/location` | Update an existing rider's position |
| GET | `/api/riders/{id}/offers` | List live offers |
| POST | `/api/riders/{id}/offers/{offerId}/accept` | Accept a live offer |
| GET | `/api/orders/{id}` | Retrieve the order |
| GET | `/api/orders/{id}/track` | Subscribe to SSE order events |
| POST | `/api/support/ask` | Answer from order and delay tools |
| GET | `/api/ops/delays` | Count overdue orders by reason |

Example order body, with monetary amounts in integer minor units

```json
{"pickup":{"lat":12.97,"lng":77.59},"dropoff":{"lat":12.98,"lng":77.60},"total":1500}
```

Status bodies have the form `{"status":"READY"}`. An optional `promised_at`
is a Unix timestamp in seconds. Support accepts
`{"order_id":"...","question":"Why is my order late?"}`.
Errors use `{"error":{"code":"...","message":"..."}}`.

SSE emits `order` events containing the current order view. The stream starts
with a snapshot and supports `Last-Event-ID` replay. Rider pings update the
location and ETA for assigned orders. ETA uses straight-line distance at
18 km/h plus a two-minute allowance, so it is approximate and does not account
for roads or traffic.

## Dispatch and storage

The READY transition writes a queue job in the same transaction. The worker
finds riders within 5 km using a spatial index and distance calculation.
Pending offers reserve capacity for 30 seconds. On expiration the worker
tries the next eligible rider, preferring riders who have not yet been tried.
When nobody is available it retries after three seconds.

SQLite write transactions use `BEGIN IMMEDIATE`, serializing selection and
acceptance. A partial unique index permits only one pending offer per order.
Acceptance checks the expiration inside the transaction and assigns the rider
only if the order is still READY and unassigned. Active assignments and pending
offers count toward capacity. Riders with no ping for 60 seconds are excluded;
the worker publishes offline changes for assigned orders.

Location writes update the rider row and RTree in one transaction. SQLite WAL
allows concurrent readers, while writes remain serialized. This design suits a
single-instance prototype. Higher write volume and multiple hosts would require
shared storage and a different concurrency design. SSE currently polls the
event table per subscriber, and events are retained indefinitely.

## Tests and simulation

```powershell
python -m unittest discover -s tests -v
python simulate.py
```

The simulator uses a temporary database, 200 orders and 100 moving riders by
default. It creates trusted payment fixtures in-process and exercises the
dispatch engine directly. Use `--orders`, `--riders` and `--seconds` to
change the run size. The tests cover concurrent acceptance, capacity,
expiration, idempotency, transitions, tracking data and HTTP basics.

## Outstanding integrations

The requested JWT roles and ownership checks, signed webhook verification,
evaluation actor provisioning and deployment secret are missing. The local
payment recorder accepts only already-trusted events and has no HTTP ingestion
path. The support feature uses deterministic local tool calls and templates;
it does not call a language model. No public repository or deployment has been
created.

## AI usage log

- The support endpoint calls local order lookup and delay classification
  functions and formats their results with templates. It does not use a
  hosted language model.
- The implementation and documentation were developed with an AI coding
  assistant. The test suite and local simulator provide reproducible checks
  for the dispatch behavior.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the data model, concurrency design
and storage trade-offs.
