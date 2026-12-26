import concurrent.futures
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from tomato import auth, dispatch, orders
from tomato.api import create_app
from tomato.store import Store


def sign_webhook(secret: str, raw_body: bytes, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    signed = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "test.db")
        self.store = Store(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def ready(self, key):
        data = {"pickup": {"lat": 12.9, "lng": 77.6},
                "dropoff": {"lat": 12.91, "lng": 77.61}, "total": 1200}
        order = orders.create(self.store, key, data)
        orders.record_payment(self.store, "payment-" + key, order["id"], 1200)
        orders.transition(self.store, order["id"], "ACCEPTED")
        orders.transition(self.store, order["id"], "READY")
        return order["id"]

    def test_idempotency_and_state(self):
        data = {"pickup": {"lat": 0, "lng": 0}, "dropoff": {"lat": 1, "lng": 1}, "total": 500}
        first = orders.create(self.store, "key", data)
        self.assertEqual(first["id"], orders.create(self.store, "key", data)["id"])
        with self.assertRaises(orders.Conflict):
            orders.create(self.store, "key", {**data, "total": 600})
        with self.assertRaises(orders.Conflict):
            orders.transition(self.store, first["id"], "ACCEPTED")
        self.assertTrue(orders.record_payment(self.store, "event", first["id"], 500))
        self.assertFalse(orders.record_payment(self.store, "event", first["id"], 500))
        with self.assertRaises(orders.Conflict):
            orders.transition(self.store, first["id"], "DELIVERED")

    def test_concurrent_dispatch_and_accept(self):
        for i in range(5):
            rid = f"r{i}"
            self.store.rider(rid, 2)
            self.store.location(rid, 12.9 + i * .001, 77.6)
        for i in range(30):
            self.ready(str(i))
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda _: dispatch.dispatch_one(self.store), range(40)))
        with self.store.connection() as db:
            offers = db.execute("SELECT id,rider_id FROM offers WHERE state='pending'").fetchall()
        self.assertEqual(len(offers), 10)
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda o: dispatch.accept(self.store, o["rider_id"], o["id"]),
                                    list(offers) * 3))
        self.assertEqual(sum(r is not None for r in results), 10)
        with self.store.connection() as db:
            counts = db.execute("SELECT count(*) AS n FROM orders WHERE rider_id IS NOT NULL GROUP BY rider_id").fetchall()
        self.assertTrue(all(row["n"] <= 2 for row in counts))

    def test_expired_offer_moves_to_next(self):
        for rid, lat in [("near", 12.9), ("far", 12.901)]:
            self.store.rider(rid)
            self.store.location(rid, lat, 77.6)
        oid = self.ready("expiry")
        dispatch.dispatch_one(self.store)
        with self.store.connection(True) as db:
            first = db.execute("SELECT * FROM offers WHERE order_id=?", (oid,)).fetchone()
            db.execute("UPDATE offers SET expires=? WHERE id=?", (time.time() - 1, first["id"]))
            db.execute("UPDATE jobs SET due=0 WHERE order_id=?", (oid,))
        self.assertEqual(first["rider_id"], "near")
        self.assertIsNone(dispatch.accept(self.store, "near", first["id"]))
        dispatch.dispatch_one(self.store)
        with self.store.connection() as db:
            second = db.execute("SELECT rider_id FROM offers WHERE order_id=? AND state='pending'", (oid,)).fetchone()
        self.assertEqual(second["rider_id"], "far")

    def test_offline_and_tracking(self):
        self.store.rider("r")
        self.store.location("r", 12.9, 77.6)
        oid = self.ready("track")
        dispatch.dispatch_one(self.store)
        with self.store.connection() as db:
            offer = db.execute("SELECT id FROM offers WHERE order_id=?", (oid,)).fetchone()
        dispatch.accept(self.store, "r", offer["id"])
        self.store.location("r", 12.905, 77.605)
        with self.store.connection() as db:
            view = dispatch.order_view(db, oid)
            self.assertIn("eta_seconds", view)
            self.assertGreater(db.execute("SELECT count(*) FROM events WHERE order_id=?", (oid,)).fetchone()[0], 3)
        with self.store.connection(True) as db:
            db.execute("UPDATE riders SET seen=0 WHERE id='r'")
        with self.store.connection() as db:
            self.assertFalse(dispatch.order_view(db, oid)["rider_location"]["online"])

    def test_http_contract(self):
        cust_headers = {"Authorization": f"Bearer {auth.create_token('cust-1', 'customer')}"}
        rest_headers = {"Authorization": f"Bearer {auth.create_token('rest-1', 'restaurant')}"}
        with TestClient(create_app(self.path)) as client:
            body = {"pickup": {"lat": 1, "lng": 2}, "dropoff": {"lat": 2, "lng": 3}, "total": 100}
            response = client.post("/api/orders", json=body, headers={**cust_headers, "Idempotency-Key": "http"})
            self.assertEqual(response.status_code, 201)
            oid = response.json()["id"]
            self.assertEqual(client.get(f"/api/orders/{oid}", headers=cust_headers).json()["status"], "PLACED")
            self.assertEqual(client.post(f"/api/orders/{oid}/status", json={"status": "READY"}, headers=rest_headers).status_code, 409)
            self.assertEqual(client.post("/api/orders", json=body, headers=cust_headers).status_code, 422)
            answer = client.post("/api/support/ask", json={"order_id": oid, "question": "Where is my order?"}, headers=cust_headers)
            self.assertEqual(answer.json()["status"], "PLACED")
            self.assertEqual(client.get("/docs").status_code, 200)
            self.assertEqual(client.get("/").status_code, 200)

    def test_auth_and_roles(self):
        cust1 = {"Authorization": f"Bearer {auth.create_token('cust-1', 'customer')}"}
        cust2 = {"Authorization": f"Bearer {auth.create_token('cust-2', 'customer')}"}
        rider1 = {"Authorization": f"Bearer {auth.create_token('rider-1', 'rider')}"}
        rider2 = {"Authorization": f"Bearer {auth.create_token('rider-2', 'rider')}"}
        admin = {"Authorization": f"Bearer {auth.create_token('admin-1', 'admin')}"}
        self.store.rider("rider-1", 2)
        with TestClient(create_app(self.path)) as client:
            body = {"pickup": {"lat": 12.9, "lng": 77.6}, "dropoff": {"lat": 12.91, "lng": 77.61}, "total": 250}
            self.assertEqual(client.post("/api/orders", json=body, headers={"Idempotency-Key": "noauth"}).status_code, 401)
            self.assertEqual(client.post("/api/orders", json=body, headers={**rider1, "Idempotency-Key": "wrongrole"}).status_code, 403)
            created = client.post("/api/orders", json=body, headers={**cust1, "Idempotency-Key": "auth-ok"})
            self.assertEqual(created.status_code, 201)
            oid = created.json()["id"]
            self.assertEqual(client.get(f"/api/orders/{oid}", headers=cust2).status_code, 403)
            self.assertEqual(client.post("/api/riders/rider-1/location", json={"lat": 12.9, "lng": 77.6}, headers=rider2).status_code, 403)
            self.assertEqual(client.post("/api/riders/rider-1/location", json={"lat": 12.9, "lng": 77.6}, headers=rider1).status_code, 200)
            self.assertEqual(client.get("/api/ops/delays", headers=cust1).status_code, 403)
            self.assertEqual(client.get("/api/ops/delays", headers=admin).status_code, 200)

    def test_eval_actors_hook(self):
        payload = {
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.97, "lng": 77.59},
            "rider_capacity": 3,
        }
        with mock.patch.dict(os.environ, {"ENABLE_EVAL_HOOK": "false"}):
            with TestClient(create_app(self.path)) as client:
                self.assertEqual(client.post("/api/eval/actors", json=payload).status_code, 404)
        with mock.patch.dict(os.environ, {"ENABLE_EVAL_HOOK": "true"}):
            with TestClient(create_app(self.path)) as client:
                res = client.post("/api/eval/actors", json=payload)
                self.assertEqual(res.status_code, 200)
                data = res.json()
                self.assertEqual(len(data["riders"]), 2)
                self.assertEqual(len(data["restaurants"]), 1)
                self.assertEqual(len(data["customers"]), 1)
                self.assertEqual(data["riders"][0]["capacity"], 3)
                rider_headers = {"Authorization": f"Bearer {data['riders'][0]['token']}"}
                self.assertEqual(client.get(f"/api/riders/{data['riders'][0]['id']}/offers", headers=rider_headers).status_code, 200)

    def test_payment_webhook_verification_and_replay(self):
        secret = "whsec_aiopen_r2_test"
        cust_headers = {"Authorization": f"Bearer {auth.create_token('cust-w', 'customer')}"}
        rest_headers = {"Authorization": f"Bearer {auth.create_token('rest-w', 'restaurant')}"}
        with mock.patch.dict(os.environ, {"PAYMENT_WEBHOOK_SECRET": secret}):
            with TestClient(create_app(self.path)) as client:
                order_body = {"pickup": {"lat": 12.9, "lng": 77.6}, "dropoff": {"lat": 12.91, "lng": 77.61}, "total": 500}
                created = client.post("/api/orders", json=order_body, headers={**cust_headers, "Idempotency-Key": "wh-1"})
                self.assertEqual(created.status_code, 201)
                oid = created.json()["id"]
                self.assertEqual(client.post(f"/api/orders/{oid}/status", json={"status": "ACCEPTED"}, headers=rest_headers).status_code, 409)

                event = {"id": "evt_123", "type": "payment.succeeded", "data": {"order_id": oid, "amount": 500}}
                raw = json.dumps(event).encode("utf-8")

                bad_sig = client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json", "X-Signature": "t=1,v1=deadbeef"})
                self.assertEqual(bad_sig.status_code, 401)

                stale_sig = sign_webhook(secret, raw, timestamp=int(time.time()) - 600)
                stale = client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json", "X-Signature": stale_sig})
                self.assertEqual(stale.status_code, 401)

                valid_sig = sign_webhook(secret, raw)
                ok = client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json", "X-Signature": valid_sig})
                self.assertEqual(ok.status_code, 200)
                self.assertFalse(ok.json()["duplicate"])

                replay = client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json", "X-Signature": valid_sig})
                self.assertEqual(replay.status_code, 200)
                self.assertTrue(replay.json()["duplicate"])

                accepted = client.post(f"/api/orders/{oid}/status", json={"status": "ACCEPTED"}, headers=rest_headers)
                self.assertEqual(accepted.status_code, 200)
                self.assertEqual(accepted.json()["status"], "ACCEPTED")


class BonusDispatchTests(unittest.TestCase):
    def pair(self, id, pickup_lat, pickup_lng, drop_lat, drop_lng):
        return {"id": id, "status": "READY", "pickup_lat": pickup_lat, "pickup_lng": pickup_lng,
                "drop_lat": drop_lat, "drop_lng": drop_lng}

    def test_batch_detour_limits(self):
        first = self.pair("one", 0, 0, 0, .05)
        far_pickup = self.pair("two", .02, 0, 0, .05)
        opposite_drop = self.pair("two", .001, 0, 0, -.05)
        self.assertIsNone(dispatch.route_for_pair(first, far_pickup, 0, 0))
        self.assertIsNone(dispatch.route_for_pair(first, opposite_drop, 0, 0))

    def test_batch_route_respects_pickup_before_dropoff(self):
        first = self.pair("one", 0, 0, 0, .02)
        second = self.pair("two", .001, 0, .001, .019)
        route = dispatch.route_for_pair(first, second, 0, 0)
        self.assertIsNotNone(route)
        positions = {(stop["order_id"], stop["type"]): i for i, stop in enumerate(route)}
        self.assertEqual(len(positions), 4)
        for order_id in ("one", "two"):
            self.assertLess(positions[(order_id, "pickup")], positions[(order_id, "dropoff")])

    def test_surge_multiplier(self):
        self.assertEqual(dispatch.surge_multiplier(3, 2), 1.0)
        self.assertEqual(dispatch.surge_multiplier(8, 4), 1.12)
        self.assertEqual(dispatch.surge_multiplier(10, 1), 2.0)
        self.assertEqual(dispatch.surge_multiplier(2, 0), 1.12)
