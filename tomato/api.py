import asyncio
import json
import os
import time
from contextlib import asynccontextmanager, suppress
from typing import Literal

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import dispatch, orders, support
from .store import Store


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class NewOrder(BaseModel):
    pickup: Point
    dropoff: Point
    total: int = Field(gt=0, le=100000000)
    promised_at: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class StatusChange(BaseModel):
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Question(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=1000)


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

    @app.post("/api/orders", status_code=201)
    def create_order(body: NewOrder, idempotency_key: str = Header(min_length=1, max_length=200)):
        return orders.create(store, idempotency_key, body.model_dump())

    @app.post("/api/orders/{order_id}/status")
    def change_status(order_id: str, body: StatusChange):
        return orders.transition(store, order_id, body.status)

    @app.get("/api/orders/{order_id}")
    def get_order(order_id: str):
        with store.connection() as db:
            result = dispatch.order_view(db, order_id)
        if result is None:
            raise orders.Missing("Order not found")
        return result

    @app.post("/api/riders/{rider_id}/location")
    def location(rider_id: str, body: Point):
        if not store.location(rider_id, body.lat, body.lng):
            raise orders.Missing("Rider not found")
        return {"ok": True}

    @app.get("/api/riders/{rider_id}/offers")
    def offers(rider_id: str):
        with store.connection() as db:
            if not db.execute("SELECT 1 FROM riders WHERE id=?", (rider_id,)).fetchone():
                raise orders.Missing("Rider not found")
            rows = db.execute("""SELECT id AS offer_id,order_id FROM offers
                WHERE rider_id=? AND state='pending' AND expires>? ORDER BY created""",
                (rider_id, time.time())).fetchall()
        return {"offers": [dict(row) for row in rows]}

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
    def accept_offer(rider_id: str, offer_id: str):
        result = dispatch.accept(store, rider_id, offer_id)
        if result is None:
            raise orders.Conflict("Offer is unavailable or expired")
        return result

    @app.get("/api/orders/{order_id}/track")
    async def track(order_id: str, request: Request):
        def snapshot():
            with store.connection() as db:
                db.execute("BEGIN")
                seq = db.execute("SELECT coalesce(max(seq),0) FROM events WHERE order_id=?",
                                 (order_id,)).fetchone()[0]
                view = dispatch.order_view(db, order_id)
                return seq, view

        seq, view = await asyncio.to_thread(snapshot)
        if view is None:
            raise orders.Missing("Order not found")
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
                for row in rows:
                    seq = row["seq"]
                    yield f"id: {seq}\nevent: order\ndata: {row['payload']}\n\n"
                ticks += 1
                if ticks % 20 == 0:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    @app.post("/api/support/ask")
    def ask(body: Question):
        return support.ask(store, body.order_id, body.question)

    @app.get("/api/ops/delays")
    def delays():
        return support.delay_summary(store)

    @app.post("/api/payments/webhook")
    def payment_webhook():
        return error("integration_unavailable", "Verified payment integration is not installed", 501)

    @app.post("/api/eval/actors")
    def eval_actors():
        return error("integration_unavailable", "Evaluation identity integration is not installed", 501)

    return app


app = create_app()
