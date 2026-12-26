# Tomato Live architecture

## Components

```text
  Order / rider clients
           |
           v
      FastAPI API -------> SQLite WAL
           |                  ^
           |                  |
           |             Dispatch worker
           |                  |
           +---- SSE <--- event rows

  Support request --> order lookup --> delay classifier --> response
```

The API and worker share a process. An order becoming READY inserts a durable
job in the same transaction as the state change. The worker polls for due jobs,
selects an eligible rider and records an offer. Acceptance occurs in a separate
request. The SSE endpoint reads the event log and supports replay by sequence.

## Data model

| Table | Contents |
| --- | --- |
| `orders` | Idempotency key, original request, state, amount, payment flag, coordinates, rider and timestamps |
| `riders` | Rider identifier, capacity, latest coordinates and last-seen time |
| `rider_geo` | SQLite RTree mapping rider row IDs to point bounds |
| `offers` | Order and rider references, state, creation and expiry times |
| `jobs` | One scheduled dispatch job per order |
| `events` | Ordered JSON snapshots for tracking |
| `payments` | Recorded payment event IDs, order references and amounts |

The order state progression is PLACED, ACCEPTED, READY, PICKED_UP and DELIVERED.
Cancellation is allowed before pickup. Acceptance requires a recorded payment.
The payment recorder currently receives trusted in-process events only.

## Concurrency and dispatch

Write transactions begin with `BEGIN IMMEDIATE`. SQLite serializes writers,
so dispatch selection, capacity accounting and offer creation occur without
another writer changing the same records midway through the transaction.
A partial unique index on pending offers permits one pending offer per order.
Active orders and unexpired pending offers both consume capacity.

The acceptance transaction checks the offer state and expiry after acquiring
the write lock. It also checks that the order is READY and unassigned and that
the rider is online and below capacity. An expired offer cannot assign an
order. The worker marks it expired and tries another eligible rider.

Location updates replace the rider's coordinates and RTree entry together.
Candidate selection uses a latitude bound in the RTree and computes exact
great-circle distances for the resulting candidates. Riders with no update
for 60 seconds are excluded. The worker periodically marks them offline and
publishes changes for their active orders.

## Trade-offs

SQLite WAL supports concurrent readers and a single writer. It keeps the
prototype self-contained, but sustained writes and multiple hosts need a
different storage and coordination design. PostgreSQL with spatial indexing
or Redis GEO are options for larger deployments. Any replacement must preserve
atomic capacity reservation and offer acceptance.

SSE currently polls the event table per subscriber. Events are retained
indefinitely. ETA uses straight-line distance and a fixed speed, with no road
or traffic data. A production tracking system would need event retention and
more efficient fan-out.
