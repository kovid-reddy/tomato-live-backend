import json
import time

from .dispatch import enqueue, order_view, publish
from .store import identifier


class Conflict(Exception):
    pass


class Missing(Exception):
    pass


def create(store, key, data, customer_id=None, restaurant_id=None):
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
    with store.connection(True) as db:
        old = db.execute("SELECT id,request FROM orders WHERE idem=?", (key,)).fetchone()
        if old:
            if old["request"] != canonical:
                raise Conflict("Idempotency key was used with a different request")
            return order_view(db, old["id"])
        oid, now = identifier(), time.time()
        db.execute("""INSERT INTO orders(id,idem,request,status,total,pickup_lat,pickup_lng,
                   drop_lat,drop_lng,customer_id,restaurant_id,created,updated,promised_at)
                   VALUES (?,?,?,'PLACED',?,?,?,?,?,?,?,?,?,?)""",
                   (oid, key, canonical, data["total"], data["pickup"]["lat"],
                    data["pickup"]["lng"], data["dropoff"]["lat"], data["dropoff"]["lng"],
                    customer_id, restaurant_id, now, now, data.get("promised_at")))
        publish(db, oid)
        return order_view(db, oid)


def record_payment(store, event_id, order_id, amount):
    with store.connection(True) as db:
        old = db.execute("SELECT * FROM payments WHERE event_id=?", (event_id,)).fetchone()
        if old:
            if old["order_id"] != order_id or old["amount"] != amount:
                raise Conflict("Payment event differs from the recorded event")
            return False
        order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            raise Missing("Order not found")
        if order["total"] != amount or order["status"] == "CANCELLED":
            raise Conflict("Payment does not match an active order")
        db.execute("INSERT INTO payments VALUES (?,?,?)", (event_id, order_id, amount))
        db.execute("UPDATE orders SET paid=1,updated=? WHERE id=?", (time.time(), order_id))
        publish(db, order_id)
        return True


NEXT = {"PLACED": {"ACCEPTED", "CANCELLED"}, "ACCEPTED": {"READY", "CANCELLED"},
        "READY": {"PICKED_UP", "CANCELLED"}, "PICKED_UP": {"DELIVERED"},
        "DELIVERED": set(), "CANCELLED": set()}


def transition(store, oid, status):
    with store.connection(True) as db:
        row = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not row:
            raise Missing("Order not found")
        if status == row["status"]:
            return order_view(db, oid)
        if status not in NEXT[row["status"]]:
            raise Conflict("Illegal order transition")
        if status == "ACCEPTED" and not row["paid"]:
            raise Conflict("Payment is required before acceptance")
        if status == "PICKED_UP" and not row["rider_id"]:
            raise Conflict("A rider must accept before pickup")
        db.execute("UPDATE orders SET status=?,updated=? WHERE id=?", (status, time.time(), oid))
        if status == "READY":
            enqueue(db, oid)
        if status == "CANCELLED":
            db.execute("DELETE FROM jobs WHERE order_id=?", (oid,))
            db.execute("UPDATE offers SET state='cancelled' WHERE order_id=? AND state='pending'", (oid,))
        publish(db, oid)
        return order_view(db, oid)
