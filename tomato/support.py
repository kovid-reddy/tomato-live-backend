import time
from collections import Counter

from .dispatch import order_view
from .orders import Missing


def classify_delay(order):
    if order["status"] in ("DELIVERED", "CANCELLED"):
        return "closed"
    deadline = order.get("promised_at")
    if not deadline or time.time() <= deadline:
        return "no_confirmed_delay"
    if order["status"] == "PLACED" and not order["paid"]:
        return "payment_pending"
    if order["status"] == "ACCEPTED":
        return "preparation"
    if order["status"] == "READY" and not order["rider_id"]:
        return "awaiting_rider"
    if order.get("rider_location", {}).get("online") is False:
        return "location_stale"
    return "delivery_overdue"


def ask(store, oid, question):
    # Local tool dispatcher. All answers are assembled from tool results.
    calls = []
    def get_order():
        calls.append("get_order")
        with store.connection() as db:
            result = order_view(db, oid)
        if result is None:
            raise Missing("Order not found")
        return result
    def get_delay(order):
        calls.append("classify_delay")
        return classify_delay(order)
    order = get_order()
    if "late" in question.lower() or "delay" in question.lower():
        reason = get_delay(order)
        answer = f"Order status is {order['status']}. Delay classification: {reason}."
    else:
        reason = None
        answer = f"Order status is {order['status']}."
        if "eta_seconds" in order:
            answer += f" Estimated delivery time is {order['eta_seconds']} seconds."
    return {"answer": answer, "order_id": oid, "status": order["status"],
            "delay_reason": reason, "tool_calls": calls}


def delay_summary(store):
    with store.connection() as db:
        rows = db.execute("""SELECT id FROM orders WHERE promised_at < ?
                             AND status NOT IN ('DELIVERED','CANCELLED')""",
                          (time.time(),)).fetchall()
        reasons = Counter(classify_delay(order_view(db, row["id"])) for row in rows)
    return {"overdue_orders": len(rows), "reasons": dict(reasons)}
