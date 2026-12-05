"""Mock order system (a JSON file) and the tools the Live sessions can call."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
SEED = ROOT / "seed.json"
DB = ROOT / "data" / "db.json"
RULES = ROOT / "fleet_rules.md"
DONE = {"delivered", "attempt_failed"}
OPTIONS = ["reattempt", "return_to_hub", "leave_with_security"]  # what a supervisor can approve
IST = timezone(timedelta(hours=5, minutes=30))  # fixed offset: Cloud Run's clock is UTC and needs no tzdata this way

# shortcut: one in-memory dict saved to a JSON file; swap for Firestore if we need multiple server instances.
db = json.loads((DB if DB.exists() else SEED).read_text())
# The one customer call, not saved to disk: {"order_id", "status"}.
# status: ringing -> connected -> note_saved -> ended, or ringing -> declined / no answer -> waiting -> ringing -> unreachable.
call = {}


def save():
    DB.parent.mkdir(exist_ok=True)
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=2, ensure_ascii=False))
    tmp.replace(DB)  # atomic swap: a crash mid-write can't leave a half-written db.json


def reset():
    db.clear()
    db.update(json.loads(SEED.read_text()))
    call.clear()
    save()


def now():
    return datetime.now(IST).isoformat(timespec="seconds")


def find_order(order_id):
    """The stored order with this id ("#4835" and 4835 work too), or KeyError."""
    order_id = str(order_id).strip().lstrip("#")
    order = next((o for o in db["orders"] if o["id"] == order_id), None)
    if not order:
        raise KeyError(f"order {order_id} not found")
    return order


def get_order(order_id=None):
    """The given order, or the rider's next pending one, with the saved note for its address."""
    if order_id:
        try:
            order = find_order(order_id)
        except KeyError as e:
            return {"error": e.args[0]}
    else:
        order = next((o for o in db["orders"] if o["status"] not in DONE), None)
        if not order:
            return {"error": "no pending orders"}
    address = db["addresses"][order["address_id"]]
    return {**order, "address": address["text"], "saved_note": address["note"]}


def call_customer(order_id=None):
    """Ring the customer's phone page for this order (or the next one)."""
    order = get_order(order_id)
    if "error" in order:
        return order
    call.update(order_id=order["id"], status="ringing")
    return {"status": "ringing", "customer": order["customer"]}


def save_delivery_note(order_id, language, available, gate="", landmark="", floor="", if_no_answer=""):
    """Save the customer's directions on their order and its address, so later orders reuse them.
    The server fills in order_id from the customer's own call; the model never chooses it."""
    order = find_order(order_id)
    note = {"available": available, "gate": gate, "landmark": landmark, "floor": floor, "if_no_answer": if_no_answer,
            "language": language}  # the next call to this address opens in this language
    order["note"] = note
    order["customer_language"] = language
    db["addresses"][order["address_id"]]["note"] = note
    if call.get("order_id") == order["id"] and call.get("status") == "connected":
        call["status"] = "note_saved"  # the rider's mic opens again even if the customer never taps Hang up
    save()
    return {"saved": True, "order_id": order["id"]}


def send_message(order_id):
    """Mock WhatsApp to the customer when they miss the call (run by the server, not the model)."""
    order = find_order(order_id)
    cod = f" Please keep ₹{order['cod_amount']:,} ready (COD)." if order["payment"] == "COD" else ""
    db["messages"].append({"order_id": order["id"], "to": order["customer"], "channel": "whatsapp", "at": now(),
                           "text": f"Your rider is at your address with order #{order['id']}. Please answer their call.{cod}"})
    save()


def search_fleet_rules(query=""):
    """The fleet's delivery rules. shortcut: returns the whole file; use Agent Search once the SOP is longer than a page."""
    return {"rules": RULES.read_text()}


def request_approval(order_id, reason):
    """Ask the supervisor (on /ops) what to do. The options come from the rules in code, so the model can't offer a
    forbidden one: never leave a COD or fragile order with security (fleet rules 1 and 3)."""
    order = find_order(order_id)
    blocked = order["payment"] == "COD" or "fragile" in order["flags"]
    options = [o for o in OPTIONS if not (blocked and o == "leave_with_security")]
    approval = {"id": f"AP{len(db['approvals']) + 1}", "order_id": order["id"], "reason": reason,
                "options": options, "status": "pending", "at": now()}
    db["approvals"].append(approval)
    save()
    return {"approval_id": approval["id"], "status": "pending", "options": options}


def decide(approval_id, option):
    """The supervisor's choice on /ops. Only a pending approval and one of its offered options are accepted."""
    approval = next((a for a in db["approvals"] if a["id"] == approval_id), None)
    if not approval or approval["status"] != "pending" or option not in approval["options"]:
        return {"error": "no pending approval with that option"}
    approval.update(status="approved", decision=option, decided_at=now())
    save()
    return approval


def mark_delivered(order_id):
    order = find_order(order_id)
    order["status"] = "delivered"
    save()
    return get_order(order["id"])


def log_failed_attempt(order_id, reason):
    """Log a failed delivery attempt with the supervisor's latest decision; the order leaves the rider's queue."""
    order = find_order(order_id)
    decision = next((a["decision"] for a in reversed(db["approvals"])
                     if a["order_id"] == order["id"] and a["status"] == "approved"), None)
    db["attempts"].append({"order_id": order["id"], "reason": reason, "decision": decision, "at": now()})
    order["status"] = "attempt_failed"
    save()
    return get_order(order["id"])


RIDER_TOOLS = [{"function_declarations": [
    {
        "name": "get_order",
        "description": "Get the rider's next pending order (or a specific order by id): customer, address, "
                       "payment (prepaid or COD amount), status, and any saved delivery note for the address.",
        "parameters": {"type": "OBJECT", "properties": {
            "order_id": {"type": "STRING", "description": "Order number, e.g. 4821. Omit for the next order."},
        }},
        "behavior": "BLOCKING",  # never let the model talk before the data arrives
    },
    {
        "name": "call_customer",
        "description": "Phone the customer of the rider's next order (or a given order) to check they are available "
                       "and get gate, landmark, floor and handover instructions. Their answer arrives later as a "
                       "[CUSTOMER UPDATE] message.",
        "parameters": {"type": "OBJECT", "properties": {
            "order_id": {"type": "STRING", "description": "Order number, e.g. 4821. Omit for the next order."},
        }},
        "behavior": "BLOCKING",
    },
    {
        "name": "mark_delivered",
        "description": "Mark an order as delivered, when the rider says it is delivered or the supervisor approved "
                       "leaving it with security.",
        "parameters": {"type": "OBJECT", "properties": {"order_id": {"type": "STRING"}}, "required": ["order_id"]},
        "behavior": "BLOCKING",
    },
    {
        "name": "search_fleet_rules",
        "description": "Look up the fleet's delivery rules (COD, OTP, fragile items, security handover, customer "
                       "not reachable). Check them before deciding what to do with an order.",
        "parameters": {"type": "OBJECT", "properties": {
            "query": {"type": "STRING", "description": "What you need to check, e.g. COD security handover"},
        }},
        "behavior": "BLOCKING",
    },
    {
        "name": "request_approval",
        "description": "Ask the supervisor to decide what to do with an order the rider cannot deliver. The allowed "
                       "options are worked out from the fleet rules. The decision arrives later as a [SUPERVISOR] message.",
        "parameters": {"type": "OBJECT", "properties": {
            "order_id": {"type": "STRING"},
            "reason": {"type": "STRING", "description": "Short reason, e.g. customer unreachable after WhatsApp and one retry"},
        }, "required": ["order_id", "reason"]},
        "behavior": "BLOCKING",
    },
    {
        "name": "log_failed_attempt",
        "description": "Log a failed delivery attempt with a short reason, after the supervisor decided on a "
                       "reattempt or a return to hub.",
        "parameters": {"type": "OBJECT", "properties": {
            "order_id": {"type": "STRING"},
            "reason": {"type": "STRING"},
        }, "required": ["order_id", "reason"]},
        "behavior": "BLOCKING",
    },
]}]

CUSTOMER_TOOLS = [{"function_declarations": [
    {
        "name": "save_delivery_note",
        "description": "Save the customer's delivery instructions and pass them to the rider. Call it as soon as you "
                       "know whether they are available and their directions. Write values in short English.",
        "parameters": {"type": "OBJECT", "properties": {
            "language": {"type": "STRING", "description": "Language code the customer chose or spoke, e.g. en, hi, kn, ta, ml."},
            "available": {"type": "BOOLEAN", "description": "Can the customer receive the order now?"},
            "gate": {"type": "STRING", "description": "e.g. Gate 2"},
            "landmark": {"type": "STRING", "description": "e.g. blue building, opposite the temple"},
            "floor": {"type": "STRING", "description": "e.g. 3rd floor"},
            "if_no_answer": {"type": "STRING", "description": "What the rider should do only if nobody answers, e.g. leave with security"},
        }, "required": ["language", "available"]},
        "behavior": "BLOCKING",
    },
]}]

HANDLERS = {f.__name__: f for f in (get_order, call_customer, save_delivery_note, mark_delivered, search_fleet_rules,
                                     request_approval, log_failed_attempt)}


def run(name, args):
    """Run a tool call from the model. Any failure becomes an error result, so one bad call can't end the voice session."""
    fn = HANDLERS.get(name)
    if not fn:
        return {"error": f"unknown tool {name}"}
    try:
        return fn(**(args or {}))
    except Exception as e:
        return {"error": f"{name} failed: {e!r}"}
