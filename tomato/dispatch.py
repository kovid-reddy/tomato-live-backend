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
    result.update(metadata(db, order_id))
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


def surge_multiplier(ready_orders, available_riders):
    ratio = ready_orders / max(available_riders, 1)
    return min(2.0, round(1.0 + (ratio - 1.5) * 0.25, 2)) if ratio > 1.5 else 1.0


def route_for_pair(first, second, rider_lat, rider_lng):
    def stop(order, kind):
        prefix = "pickup" if kind == "pickup" else "drop"
        return {"order_id": order["id"], "type": kind,
                "lat": order[prefix + "_lat"], "lng": order[prefix + "_lng"]}

    pickup1, drop1 = stop(first, "pickup"), stop(first, "dropoff")
    pickup2, drop2 = stop(second, "pickup"), stop(second, "dropoff")
    picked = first["status"] == "PICKED_UP"
    if distance(pickup1["lat"], pickup1["lng"], pickup2["lat"], pickup2["lng"]) > 1.5:
        return None
    stops = [drop1, pickup2, drop2] if picked else [pickup1, drop1, pickup2, drop2]

    def leg(a, b):
        return distance(a["lat"], a["lng"], b["lat"], b["lng"])

    origin = {"lat": rider_lat, "lng": rider_lng}
    baseline = (leg(origin, drop1) if picked else leg(pickup1, drop1)) + leg(pickup2, drop2)
    from itertools import permutations
    best, best_length = None, float("inf")
    for route in permutations(stops):
        if route.index(pickup2) > route.index(drop2):
            continue
        if not picked and route.index(pickup1) > route.index(drop1):
            continue
        length = sum(leg(a, b) for a, b in zip(route, route[1:]))
        if picked:
            length += leg(origin, route[0])
        if length < best_length:
            best, best_length = route, length
    if best is None or best_length - baseline > 2.0 + 1e-9:
        return None
    return list(best)


def metadata(db, order_id):
    row = db.execute("SELECT payload FROM dispatch_metadata WHERE order_id=?", (order_id,)).fetchone()
    return json.loads(row["payload"]) if row else {}


def save_metadata(db, order_id, data):
    db.execute("INSERT INTO dispatch_metadata(order_id,payload) VALUES (?,?) "
               "ON CONFLICT(order_id) DO UPDATE SET payload=excluded.payload",
               (order_id, json.dumps(data, separators=(",", ":"))))


def offer_view(db, row):
    return {**dict(row), **metadata(db, row["order_id"])}


def rider_pair(db, rider, order, active=None):
    if active is None:
        active = db.execute("SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
                            (rider["id"],)).fetchall()
    if not active:
        return True, None, None
    if len(active) != 1 or rider["capacity"] < 2:
        return False, None, None
    route = route_for_pair(active[0], order, rider["lat"], rider["lng"])
    return route is not None, route, active[0]["id"]


def local_surge(order, ready, riders):
    lat, lng = order["pickup_lat"], order["pickup_lng"]
    demand = sum(distance(lat, lng, o["pickup_lat"], o["pickup_lng"]) <= RADIUS_KM for o in ready)
    supply = sum(r["used"] < r["capacity"] and distance(lat, lng, r["lat"], r["lng"]) <= RADIUS_KM
                 for r in riders)
    return surge_multiplier(demand, supply)


def available_riders(db, now):
    return db.execute("""
        SELECT r.*,
            (SELECT count(*) FROM orders o WHERE o.rider_id=r.id AND o.status IN ('READY','PICKED_UP')) +
            (SELECT count(*) FROM offers f WHERE f.rider_id=r.id AND f.state='pending' AND f.expires>?) AS used
        FROM riders r WHERE r.seen>? AND r.lat IS NOT NULL
    """, (now, now - ONLINE_SECONDS)).fetchall()


def dispatch_one(store, now=None):
    with store.connection(True) as db:
        now = time.time() if now is None else now
        jobs = db.execute("""
            SELECT j.order_id,j.due,o.* FROM jobs j JOIN orders o ON o.id=j.order_id
            WHERE j.due<=? ORDER BY j.due
        """, (now,)).fetchall()
        if not jobs:
            return False
        ready = db.execute("SELECT * FROM orders WHERE status='READY' AND rider_id IS NULL").fetchall()
        riders = available_riders(db, now)
        scores = {}
        for job in jobs:
            point = (job["pickup_lat"], job["pickup_lng"])
            if point not in scores:
                scores[point] = local_surge(job, ready, riders)
        job = max(jobs, key=lambda j: (scores[(j["pickup_lat"], j["pickup_lng"])], -j["due"]))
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
            db.execute("DELETE FROM dispatch_metadata WHERE order_id=?", (oid,))
        active_by_rider = {}
        for active in db.execute("SELECT * FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP')"):
            active_by_rider.setdefault(active["rider_id"], []).append(active)
        history = {row["rider_id"]: row["last"] for row in db.execute(
            "SELECT rider_id,max(created) AS last FROM offers WHERE order_id=? GROUP BY rider_id", (oid,))}
        candidates = []
        for rider in riders:
            km = distance(order["pickup_lat"], order["pickup_lng"], rider["lat"], rider["lng"])
            if rider["used"] >= rider["capacity"] or km > RADIUS_KM:
                continue
            allowed, route, paired_id = rider_pair(db, rider, order, active_by_rider.get(rider["id"], []))
            if not allowed:
                continue
            last = history.get(rider["id"], 0)
            candidates.append((last, km, rider["id"], route, paired_id))
        if not candidates:
            enqueue(db, oid, now + 3)
            return True
        fresh = [c for c in candidates if not c[0]]
        chosen = min(fresh, key=lambda c: c[1]) if fresh else min(candidates, key=lambda c: (c[0], c[1]))
        if not fresh and now - chosen[0] < OFFER_SECONDS:
            enqueue(db, oid, chosen[0] + OFFER_SECONDS)
            return True
        details = {"surge_multiplier": scores[(order["pickup_lat"], order["pickup_lng"])]}
        if chosen[3]:
            details.update(batched=True, route_stops=chosen[3])
        save_metadata(db, oid, details)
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
        allowed, route, paired_id = rider_pair(db, rider, order)
        if not allowed:
            db.execute("UPDATE offers SET state='expired' WHERE id=?", (offer_id,))
            db.execute("DELETE FROM dispatch_metadata WHERE order_id=?", (order["id"],))
            enqueue(db, order["id"], now)
            return None
        details = metadata(db, order["id"])
        details.pop("batched", None)
        details.pop("route_stops", None)
        if route:
            details.update(batched=True, route_stops=route)
            previous = metadata(db, paired_id)
            previous.update(batched=True, route_stops=route)
            save_metadata(db, paired_id, previous)
        save_metadata(db, order["id"], details)
        db.execute("UPDATE offers SET state='accepted' WHERE id=?", (offer_id,))
        db.execute("UPDATE orders SET rider_id=?,updated=? WHERE id=?", (rider_id, now, order["id"]))
        db.execute("DELETE FROM jobs WHERE order_id=?", (order["id"],))
        if paired_id:
            publish(db, paired_id)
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
