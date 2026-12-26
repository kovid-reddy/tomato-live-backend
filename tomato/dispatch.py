import asyncio
import json
import math
import time

from .store import identifier

RADIUS_KM = 5.0
OFFER_SECONDS = 30
ONLINE_SECONDS = 60


def distance(lat1, lng1, lat2, lng2):
    a, b = math.radians(lat1), math.radians(lat2)
    dlat, dlng = b - a, math.radians(lng2 - lng1)
    h = math.sin(dlat / 2)**2 + math.cos(a) * math.cos(b) * math.sin(dlng / 2)**2
    return 6371 * 2 * math.asin(min(1, math.sqrt(h)))


def enqueue(db, order_id, due=None):
    db.execute("INSERT INTO jobs VALUES (?,?) ON CONFLICT(order_id) DO UPDATE SET due=excluded.due",
               (order_id, time.time() if due is None else due))


def order_view(db, order_id):
    row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        return None
    result = {"id": row["id"], "status": row["status"], "total": row["total"],
              "paid": bool(row["paid"]), "rider_id": row["rider_id"],
              "pickup": {"lat": row["pickup_lat"], "lng": row["pickup_lng"]},
              "dropoff": {"lat": row["drop_lat"], "lng": row["drop_lng"]},
              "promised_at": row["promised_at"]}
    rider = db.execute("SELECT * FROM riders WHERE id=?", (row["rider_id"],)).fetchone()
    now = time.time()
    if rider and rider["lat"] is not None:
        result["rider_location"] = {"lat": rider["lat"], "lng": rider["lng"],
                                    "seen_at": rider["seen"],
                                    "online": now - rider["seen"] < ONLINE_SECONDS}
        if result["rider_location"]["online"] and row["status"] in ("READY", "PICKED_UP"):
            target = (row["pickup_lat"], row["pickup_lng"]) if row["status"] == "READY" else (row["drop_lat"], row["drop_lng"])
            km = distance(rider["lat"], rider["lng"], *target)
            if row["status"] == "READY":
                km += distance(row["pickup_lat"], row["pickup_lng"], row["drop_lat"], row["drop_lng"])
            result["eta_seconds"] = round(km / 18 * 3600 + 120)
    return result


def publish(db, order_id):
    payload = json.dumps(order_view(db, order_id), separators=(",", ":"))
    db.execute("INSERT INTO events(order_id,payload) VALUES (?,?)", (order_id, payload))


def dispatch_one(store, now=None):
    now = time.time() if now is None else now
    with store.connection(True) as db:
        job = db.execute("SELECT order_id FROM jobs WHERE due<=? ORDER BY due LIMIT 1", (now,)).fetchone()
        if not job:
            return False
        oid = job["order_id"]
        db.execute("DELETE FROM jobs WHERE order_id=?", (oid,))
        order = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not order or order["status"] != "READY" or order["rider_id"]:
            return True
        pending = db.execute("SELECT * FROM offers WHERE order_id=? AND state='pending'", (oid,)).fetchone()
        if pending and pending["expires"] > now:
            enqueue(db, oid, pending["expires"])
            return True
        if pending:
            db.execute("UPDATE offers SET state='expired' WHERE id=?", (pending["id"],))
        lat, lng = order["pickup_lat"], order["pickup_lng"]
        delta = RADIUS_KM / 110.0
        # Latitude bounds remain valid across the antimeridian and at the poles.
        riders = db.execute("""
            SELECT r.*,
                (SELECT count(*) FROM orders o WHERE o.rider_id=r.id AND o.status IN ('READY','PICKED_UP')) +
                (SELECT count(*) FROM offers f WHERE f.rider_id=r.id AND f.state='pending' AND f.expires>?) AS used,
                (SELECT max(f.created) FROM offers f WHERE f.order_id=? AND f.rider_id=r.id) AS last_offer
            FROM rider_geo g JOIN riders r ON r.rid=g.rid
            WHERE g.max_lat>=? AND g.min_lat<=? AND r.seen>?
        """, (now, oid, lat-delta, lat+delta, now-ONLINE_SECONDS)).fetchall()
        candidates = []
        for rider in riders:
            km = distance(lat, lng, rider["lat"], rider["lng"])
            if rider["used"] < rider["capacity"] and km <= RADIUS_KM:
                candidates.append((rider["last_offer"] or 0, km, rider["id"]))
        if not candidates:
            enqueue(db, oid, now + 3)
            return True
        # Try riders not previously offered this order first, then oldest attempts.
        fresh = [c for c in candidates if not c[0]]
        chosen = min(fresh, key=lambda c: c[1]) if fresh else min(candidates, key=lambda c: (c[0], c[1]))
        if not fresh and now - chosen[0] < OFFER_SECONDS:
            enqueue(db, oid, chosen[0] + OFFER_SECONDS)
            return True
        expires = now + OFFER_SECONDS
        db.execute("INSERT INTO offers VALUES (?,?,?,?,?,?)",
                   (identifier(), oid, chosen[2], "pending", now, expires))
        enqueue(db, oid, expires)
        return True


def accept(store, rider_id, offer_id):
    with store.connection(True) as db:
        now = time.time()
        offer = db.execute("SELECT * FROM offers WHERE id=? AND rider_id=?", (offer_id, rider_id)).fetchone()
        if not offer or offer["state"] != "pending" or offer["expires"] <= now:
            return None
        order = db.execute("SELECT * FROM orders WHERE id=?", (offer["order_id"],)).fetchone()
        rider = db.execute("SELECT * FROM riders WHERE id=?", (rider_id,)).fetchone()
        used = db.execute("SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
                          (rider_id,)).fetchone()[0]
        if not rider or now-rider["seen"] >= ONLINE_SECONDS or used >= rider["capacity"]:
            return None
        if order["status"] != "READY" or order["rider_id"]:
            return None
        db.execute("UPDATE offers SET state='accepted' WHERE id=?", (offer_id,))
        db.execute("UPDATE orders SET rider_id=?,updated=? WHERE id=?", (rider_id, now, order["id"]))
        db.execute("DELETE FROM jobs WHERE order_id=?", (order["id"],))
        publish(db, order["id"])
        return order_view(db, order["id"])


async def worker(store):
    last_sweep = 0
    while True:
        try:
            if time.time() - last_sweep >= 1:
                await asyncio.to_thread(sweep_offline, store)
                last_sweep = time.time()
            for _ in range(100):
                if not await asyncio.to_thread(dispatch_one, store):
                    break
        except Exception:
            import logging
            logging.exception("Dispatch iteration failed")
        await asyncio.sleep(0.25)


def sweep_offline(store):
    with store.connection(True) as db:
        stale = db.execute("SELECT id FROM riders WHERE online=1 AND seen<=?",
                           (time.time() - ONLINE_SECONDS,)).fetchall()
        for rider in stale:
            db.execute("UPDATE riders SET online=0 WHERE id=?", (rider["id"],))
            active = db.execute("SELECT id FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
                                (rider["id"],)).fetchall()
            for order in active:
                publish(db, order["id"])
