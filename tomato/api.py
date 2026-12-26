import asyncio
import hashlib
import hmac
import json
import os
import time
from contextlib import asynccontextmanager, suppress
from typing import Literal

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import auth, dispatch, orders, support
from .store import Store, identifier


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class NewOrder(BaseModel):
    pickup: Point
    dropoff: Point
    total: int = Field(gt=0, le=100000000)
    promised_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    restaurant_id: str | None = Field(default=None, min_length=1, max_length=128)


class StatusChange(BaseModel):
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Question(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=1000)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=200)
    customers: int = Field(default=0, ge=0, le=200)
    near: Point
    rider_capacity: int = Field(default=2, gt=0, le=20)


def _verify_webhook_signature(secret: str, header_value: str, raw_body: bytes, max_skew: int = 300) -> bool:
    if not secret or not header_value:
        return False
    parts = {}
    for item in header_value.split(","):
        if "=" not in item:
            return False
        k, v = item.split("=", 1)
        parts[k.strip()] = v.strip()
    timestamp = parts.get("t")
    signature = parts.get("v1")
    if not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts) > max_skew:
        return False
    signed = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _get_order_row(store: Store, order_id: str):
    with store.connection() as db:
        return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def _check_order_access(actor: dict, row):
    role = actor["role"]
    sub = actor["sub"]
    if role == "admin":
        return
    if role == "customer" and row["customer_id"] == sub:
        return
    if role == "restaurant" and (row["restaurant_id"] is None or row["restaurant_id"] == sub):
        return
    if role == "rider" and row["rider_id"] == sub:
        return
    raise auth.Forbidden("Not allowed to access this order")


def create_app(path=None):
    store = Store(path)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(dispatch.worker(store))
        yield
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    app = FastAPI(title="Tomato Live", version="0.1.0", lifespan=lifespan)
    app.state.store = store

    def error(code, message, status):
        return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return error("validation_error", "Invalid request fields", 422)

    @app.exception_handler(orders.Conflict)
    async def conflict_error(request, exc):
        return error("conflict", str(exc), 409)

    @app.exception_handler(orders.Missing)
    async def missing_error(request, exc):
        return error("not_found", str(exc), 404)

    @app.exception_handler(auth.Unauthorized)
    async def unauthorized_error(request, exc):
        return error("unauthorized", str(exc), 401)

    @app.exception_handler(auth.Forbidden)
    async def forbidden_error(request, exc):
        return error("forbidden", str(exc), 403)

    @app.get("/")
    def root():
        return {"status": "ok", "service": "Tomato Live", "docs": "/docs"}

    @app.post("/api/orders", status_code=201)
    def create_order(body: NewOrder, request: Request, idempotency_key: str = Header(min_length=1, max_length=200)):
        actor = auth.require_actor(request, roles={"customer", "admin"})
        payload = body.model_dump()
        customer_id = actor["sub"] if actor["role"] == "customer" else None
        return orders.create(store, idempotency_key, payload, customer_id=customer_id, restaurant_id=body.restaurant_id)

    @app.post("/api/orders/{order_id}/status")
    def change_status(order_id: str, body: StatusChange, request: Request):
        actor = auth.require_actor(request, roles={"customer", "restaurant", "rider", "admin"})
        row = _get_order_row(store, order_id)
        if row is None:
            raise orders.Missing("Order not found")
        role = actor["role"]
        if role == "customer":
            if row["customer_id"] != actor["sub"] or body.status != "CANCELLED":
                raise auth.Forbidden("Customers may only cancel their own orders")
        elif role == "restaurant":
            if row["restaurant_id"] is not None and row["restaurant_id"] != actor["sub"]:
                raise auth.Forbidden("Not allowed to update this order")
            if body.status not in ("ACCEPTED", "READY", "CANCELLED"):
                raise auth.Forbidden("Restaurants cannot set this status")
        elif role == "rider":
            if row["rider_id"] != actor["sub"]:
                raise auth.Forbidden("Not assigned to this order")
            if body.status not in ("PICKED_UP", "DELIVERED"):
                raise auth.Forbidden("Riders can only mark pickup or delivery")
        return orders.transition(store, order_id, body.status)

    @app.get("/api/orders/{order_id}")
    def get_order(order_id: str, request: Request):
        actor = auth.require_actor(request, roles={"customer", "restaurant", "rider", "admin"})
        row = _get_order_row(store, order_id)
        if row is None:
            raise orders.Missing("Order not found")
        _check_order_access(actor, row)
        with store.connection() as db:
            return dispatch.order_view(db, order_id)

    @app.post("/api/riders/{rider_id}/location")
    def location(rider_id: str, body: Point, request: Request):
        actor = auth.require_actor(request, roles={"rider", "admin"})
        if actor["role"] == "rider" and actor["sub"] != rider_id:
            raise auth.Forbidden("Cannot update another rider's location")
        if not store.location(rider_id, body.lat, body.lng):
            raise orders.Missing("Rider not found")
        return {"ok": True}

    @app.get("/api/riders/{rider_id}/offers")
    def offers(rider_id: str, request: Request):
        actor = auth.require_actor(request, roles={"rider", "admin"})
        if actor["role"] == "rider" and actor["sub"] != rider_id:
            raise auth.Forbidden("Cannot view another rider's offers")
        with store.connection() as db:
            if not db.execute("SELECT 1 FROM riders WHERE id=?", (rider_id,)).fetchone():
                raise orders.Missing("Rider not found")
            rows = db.execute("""SELECT id AS offer_id,order_id FROM offers
                WHERE rider_id=? AND state='pending' AND expires>? ORDER BY created""",
                (rider_id, time.time())).fetchall()
        with store.connection() as db:
            return {"offers": [dispatch.offer_view(db, row) for row in rows]}

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
    def accept_offer(rider_id: str, offer_id: str, request: Request):
        actor = auth.require_actor(request, roles={"rider", "admin"})
        if actor["role"] == "rider" and actor["sub"] != rider_id:
            raise auth.Forbidden("Cannot accept another rider's offer")
        result = dispatch.accept(store, rider_id, offer_id)
        if result is None:
            raise orders.Conflict("Offer is unavailable or expired")
        return result

    @app.get(
        "/api/orders/{order_id}/track",
        response_class=StreamingResponse,
        responses={200: {
            "description": "Server-sent order events",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }},
    )
    async def track(order_id: str, request: Request):
        actor = auth.require_actor(request, roles={"customer", "restaurant", "rider", "admin"}, allow_query=True)

        def snapshot():
            with store.connection() as db:
                db.execute("BEGIN")
                row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                if row is None:
                    return None, None, None
                seq = db.execute("SELECT coalesce(max(seq),0) FROM events WHERE order_id=?",
                                 (order_id,)).fetchone()[0]
                view = dispatch.order_view(db, order_id)
                return row, seq, view

        row, seq, view = await asyncio.to_thread(snapshot)
        if view is None:
            raise orders.Missing("Order not found")
        _check_order_access(actor, row)
        last = request.headers.get("last-event-id")
        if last:
            try:
                seq = max(0, int(last))
            except ValueError:
                return error("validation_error", "Invalid Last-Event-ID", 422)

        def events_after(cursor):
            with store.connection() as db:
                return db.execute("SELECT seq,payload FROM events WHERE order_id=? AND seq>? ORDER BY seq LIMIT 200",
                                  (order_id, cursor)).fetchall()

        async def stream():
            nonlocal seq
            if not last:
                yield f"id: {seq}\nevent: order\ndata: {json.dumps(view)}\n\n"
            ticks = 0
            while not await request.is_disconnected():
                rows = await asyncio.to_thread(events_after, seq)
                for r in rows:
                    seq = r["seq"]
                    yield f"id: {seq}\nevent: order\ndata: {r['payload']}\n\n"
                ticks += 1
                if ticks % 20 == 0:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.post("/api/support/ask")
    def ask(body: Question, request: Request):
        actor = auth.require_actor(request, roles={"customer", "admin"})
        row = _get_order_row(store, body.order_id)
        if row is None:
            raise orders.Missing("Order not found")
        if actor["role"] == "customer" and row["customer_id"] != actor["sub"]:
            raise auth.Forbidden("Not allowed to query this order")
        return support.ask(store, body.order_id, body.question)

    @app.get("/api/ops/delays")
    def delays(request: Request):
        auth.require_actor(request, roles={"admin"})
        return support.delay_summary(store)

    @app.post("/api/payments/webhook")
    async def payment_webhook(request: Request):
        secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "")
        raw_body = await request.body()
        sig = request.headers.get("x-signature", "")
        if not _verify_webhook_signature(secret, sig, raw_body):
            return error("invalid_signature", "Invalid or expired webhook signature", 401)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return error("validation_error", "Invalid JSON payload", 422)
        event_id = payload.get("id")
        event_type = payload.get("type")
        data = payload.get("data") or {}
        if not event_id or not event_type:
            return error("validation_error", "Missing event id or type", 422)
        if event_type == "payment.succeeded":
            order_id = data.get("order_id")
            amount = data.get("amount")
            if not order_id or not isinstance(amount, int):
                return error("validation_error", "Invalid payment event data", 422)
            created = orders.record_payment(store, event_id, order_id, amount)
            return {"ok": True, "duplicate": not created}
        return {"ok": True, "ignored": True}

    @app.post("/api/eval/actors")
    def eval_actors(body: EvalActorsRequest):
        if os.getenv("ENABLE_EVAL_HOOK", "").lower() != "true":
            return error("not_found", "Eval hook is disabled", 404)
        riders = []
        for _ in range(body.riders):
            rid = f"rider-{identifier()[:8]}"
            store.rider(rid, capacity=body.rider_capacity)
            store.location(rid, body.near.lat, body.near.lng)
            riders.append({
                "id": rid,
                "token": auth.create_token(rid, "rider"),
                "capacity": body.rider_capacity,
            })
        restaurants = []
        for _ in range(body.restaurants):
            rest_id = f"rest-{identifier()[:8]}"
            store.actor(rest_id, "restaurant")
            restaurants.append({
                "id": rest_id,
                "token": auth.create_token(rest_id, "restaurant"),
            })
        customers = []
        for _ in range(body.customers):
            cid = f"cust-{identifier()[:8]}"
            store.actor(cid, "customer")
            customers.append({
                "id": cid,
                "token": auth.create_token(cid, "customer"),
            })
        return {
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
        }

    return app


app = create_app()
