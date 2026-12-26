import os
import sqlite3
import time
import uuid
from contextlib import contextmanager


def identifier():
    return str(uuid.uuid4())


class Store:
    def __init__(self, path=None):
        self.path = path or os.getenv("TOMATO_DB", "tomato.db")
        with self.connection() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(riders)")}
            if columns and "online" not in columns:
                db.execute("ALTER TABLE riders ADD COLUMN online INTEGER NOT NULL DEFAULT 0")
            order_cols = {row["name"] for row in db.execute("PRAGMA table_info(orders)")}
            if order_cols and "customer_id" not in order_cols:
                db.execute("ALTER TABLE orders ADD COLUMN customer_id TEXT")
            if order_cols and "restaurant_id" not in order_cols:
                db.execute("ALTER TABLE orders ADD COLUMN restaurant_id TEXT")
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS actors (
                    id TEXT PRIMARY KEY,
                    role TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS riders (
                    rid INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
                    capacity INTEGER NOT NULL CHECK(capacity > 0),
                    lat REAL, lng REAL, seen REAL NOT NULL DEFAULT 0,
                    online INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS rider_seen ON riders(online,seen);
                CREATE VIRTUAL TABLE IF NOT EXISTS rider_geo USING rtree(
                    rid, min_lat, max_lat, min_lng, max_lng
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY, idem TEXT UNIQUE NOT NULL,
                    request TEXT NOT NULL, status TEXT NOT NULL,
                    total INTEGER NOT NULL, paid INTEGER NOT NULL DEFAULT 0,
                    pickup_lat REAL NOT NULL, pickup_lng REAL NOT NULL,
                    drop_lat REAL NOT NULL, drop_lng REAL NOT NULL,
                    rider_id TEXT REFERENCES riders(id),
                    customer_id TEXT,
                    restaurant_id TEXT,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    promised_at REAL
                );
                CREATE INDEX IF NOT EXISTS order_rider ON orders(rider_id,status);
                CREATE TABLE IF NOT EXISTS offers (
                    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
                    rider_id TEXT NOT NULL REFERENCES riders(id),
                    state TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer
                    ON offers(order_id) WHERE state='pending';
                CREATE INDEX IF NOT EXISTS rider_offers ON offers(rider_id,state,expires);
                CREATE INDEX IF NOT EXISTS offer_history ON offers(order_id,created);
                CREATE TABLE IF NOT EXISTS dispatch_metadata (
                    order_id TEXT PRIMARY KEY REFERENCES orders(id), payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    order_id TEXT PRIMARY KEY REFERENCES orders(id), due REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_due ON jobs(due);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL REFERENCES orders(id),
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS event_order ON events(order_id,seq);
                CREATE TABLE IF NOT EXISTS payments (
                    event_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
                    amount INTEGER NOT NULL
                );
            """)

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except BaseException:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def actor(self, actor_id, role):
        with self.connection(True) as db:
            db.execute("INSERT OR IGNORE INTO actors(id,role) VALUES (?,?)", (actor_id, role))

    def rider(self, rider_id, capacity=2):
        with self.connection(True) as db:
            db.execute("INSERT OR IGNORE INTO riders(id,capacity) VALUES (?,?)",
                       (rider_id, capacity))
            db.execute("INSERT OR IGNORE INTO actors(id,role) VALUES (?,?)",
                       (rider_id, "rider"))

    def location(self, rider_id, lat, lng):
        with self.connection(True) as db:
            row = db.execute("SELECT rid FROM riders WHERE id=?", (rider_id,)).fetchone()
            if not row:
                return False
            db.execute("UPDATE riders SET lat=?,lng=?,seen=?,online=1 WHERE id=?",
                       (lat, lng, time.time(), rider_id))
            db.execute("INSERT OR REPLACE INTO rider_geo VALUES (?,?,?,?,?)",
                       (row["rid"], lat, lat, lng, lng))
            active = db.execute(
                "SELECT id FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",
                (rider_id,)).fetchall()
            from .dispatch import publish
            for order in active:
                publish(db, order["id"])
        return True
