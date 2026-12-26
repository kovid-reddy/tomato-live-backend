"""Run a local dispatch simulation against a temporary database."""
import argparse
import math
import tempfile
import time
from pathlib import Path

from tomato import dispatch, orders
from tomato.store import Store


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--seconds", type=int, default=45)
    args = parser.parse_args()
    if min(args.orders, args.riders, args.seconds) < 1:
        parser.error("All values must be positive")
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(str(Path(tmp) / "simulation.db"))
        lat, lng = 12.97, 77.59
        for i in range(args.riders):
            rid = f"rider-{i}"
            store.rider(rid, 2)
            store.location(rid, lat + .015 * math.cos(i), lng + .015 * math.sin(i))
        for i in range(args.orders):
            body = {"pickup": {"lat": lat + .003 * math.cos(i), "lng": lng + .003 * math.sin(i)},
                    "dropoff": {"lat": lat + .01, "lng": lng + .01}, "total": 1500}
            order = orders.create(store, f"order-{i}", body)
            orders.record_payment(store, f"fixture-{i}", order["id"], 1500)
            orders.transition(store, order["id"], "ACCEPTED")
            orders.transition(store, order["id"], "READY")
        start = time.monotonic()
        tick = 0
        while time.monotonic() - start < args.seconds:
            for i in range(args.riders):
                angle = i + tick * .05
                store.location(f"rider-{i}", lat + .015 * math.cos(angle), lng + .015 * math.sin(angle))
            while dispatch.dispatch_one(store):
                pass
            with store.connection() as db:
                pending = db.execute("SELECT id,rider_id FROM offers WHERE state='pending' AND expires>?",
                                     (time.time(),)).fetchall()
            for offer in pending:
                dispatch.accept(store, offer["rider_id"], offer["id"])
            with store.connection() as db:
                assigned = db.execute("SELECT count(*) FROM orders WHERE rider_id IS NOT NULL").fetchone()[0]
                over = db.execute("""SELECT count(*) FROM (
                    SELECT r.id FROM riders r JOIN orders o ON o.rider_id=r.id
                    WHERE o.status IN ('READY','PICKED_UP') GROUP BY r.id HAVING count(*)>r.capacity
                )""").fetchone()[0]
            print(f"Tick {tick}: assigned={assigned}/{args.orders}, overloaded_riders={over}", flush=True)
            tick += 1
            remaining = args.seconds - (time.monotonic() - start)
            if remaining > 0:
                time.sleep(min(5, remaining))


if __name__ == "__main__":
    main()
