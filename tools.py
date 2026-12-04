"""Mock order system (a JSON file) and the tools the Live sessions can call."""
import json
from pathlib import Path

ROOT = Path(__file__).parent
SEED = ROOT / "seed.json"
DB = ROOT / "data" / "db.json"
DONE = {"delivered", "failed"}

# shortcut: one in-memory dict saved to a JSON file; swap for Firestore if we need multiple server instances.
db = json.loads((DB if DB.exists() else SEED).read_text())


def save():
    DB.parent.mkdir(exist_ok=True)
    tmp = DB.with_suffix(".tmp")
    tmp.write_text(json.dumps(db, indent=2, ensure_ascii=False))
    tmp.replace(DB)  # atomic swap: a crash mid-write can't leave a half-written db.json


def reset():
    db.clear()
    db.update(json.loads(SEED.read_text()))
    save()


def get_order(order_id=None):
    """The given order, or the rider's next pending one, with the saved note for its address."""
    if order_id:
        order_id = str(order_id).strip().lstrip("#")
        order = next((o for o in db["orders"] if o["id"] == order_id), None)
    else:
        order = next((o for o in db["orders"] if o["status"] not in DONE), None)
    if not order:
        return {"error": f"order {order_id} not found" if order_id else "no pending orders"}
    address = db["addresses"][order["address_id"]]
    return {**order, "address": address["text"], "saved_note": address["note"]}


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
]}]

HANDLERS = {"get_order": get_order}


def run(name, args):
    """Run a tool call from the model. Any failure becomes an error result, so one bad call can't end the voice session."""
    fn = HANDLERS.get(name)
    if not fn:
        return {"error": f"unknown tool {name}"}
    try:
        return fn(**(args or {}))
    except Exception as e:
        return {"error": f"{name} failed: {e!r}"}
