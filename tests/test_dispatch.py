import concurrent.futures
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tomato import dispatch, orders
from tomato.api import create_app
from tomato.store import Store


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
            db.execute("UPDATE offers SET expires=? WHERE id=?", (time.time()-1, first["id"]))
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
        with TestClient(create_app(self.path)) as client:
            body = {"pickup": {"lat": 1, "lng": 2}, "dropoff": {"lat": 2, "lng": 3}, "total": 100}
            response = client.post("/api/orders", json=body, headers={"Idempotency-Key": "http"})
            self.assertEqual(response.status_code, 201)
            oid = response.json()["id"]
            self.assertEqual(client.get(f"/api/orders/{oid}").json()["status"], "PLACED")
            self.assertEqual(client.post(f"/api/orders/{oid}/status", json={"status": "READY"}).status_code, 409)
            self.assertEqual(client.post("/api/orders", json=body).status_code, 422)
            answer = client.post("/api/support/ask", json={"order_id": oid, "question": "Where is my order?"})
            self.assertEqual(answer.json()["status"], "PLACED")
            self.assertEqual(client.get("/docs").status_code, 200)
