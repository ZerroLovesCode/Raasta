import pytest

import tools


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "DB", tmp_path / "db.json")
    tools.reset()


def test_next_order_is_first_pending():
    order = tools.get_order()
    assert order["id"] == "4821" and order["payment"] == "prepaid"
    assert order["saved_note"] is None and "HSR" in order["address"]


def test_order_by_id_accepts_hash_and_skips_done():
    assert tools.get_order("#4835")["cod_amount"] == 1240
    tools.db["orders"][0]["status"] = "delivered"
    assert tools.get_order()["id"] == "4835"


def test_bad_calls_return_errors_not_exceptions():
    assert "error" in tools.get_order("9999")
    assert "error" in tools.run("get_order", {"nope": 1})
    assert "error" in tools.run("drop_table", {})


def test_note_from_call_is_saved_on_order_and_address_and_reused():
    assert tools.call_customer()["status"] == "ringing" and tools.call["order_id"] == "4821"
    assert tools.save_delivery_note("kn", True, gate="Gate 2", floor="3rd floor", if_no_answer="leave with security") == {"saved": True}
    assert tools.db["orders"][0]["customer_language"] == "kn"
    assert tools.get_order("4835")["saved_note"]["gate"] == "Gate 2"  # later order, same address: note reused


def test_note_without_a_call_is_an_error():
    assert "error" in tools.save_delivery_note("en", True)


def test_after_delivery_next_order_is_4835_with_saved_note():
    tools.call_customer()
    tools.save_delivery_note("kn", True, gate="Gate 2")
    tools.run("mark_delivered", {"order_id": "4821"})
    nxt = tools.get_order()
    assert nxt["id"] == "4835" and nxt["saved_note"]["gate"] == "Gate 2"


def test_cod_can_never_be_left_with_security():
    cod = tools.request_approval("4835", "unreachable")
    assert cod["options"] == ["reattempt", "return_to_hub"]
    assert "leave_with_security" in tools.request_approval("4821", "unreachable")["options"]  # prepaid: allowed
    assert "error" in tools.decide(cod["approval_id"], "leave_with_security")  # /ops can't force it either


def test_approved_reattempt_is_logged_and_order_leaves_queue():
    ap = tools.request_approval("4835", "unreachable")
    assert tools.decide(ap["approval_id"], "reattempt")["status"] == "approved"
    assert "error" in tools.decide(ap["approval_id"], "return_to_hub")  # decided once only
    assert tools.log_failed_attempt("4835", "customer unreachable")["status"] == "attempt_failed"
    assert tools.db["attempts"][-1]["decision"] == "reattempt"


def test_missed_call_whatsapp_mentions_cod_amount():
    tools.send_message("4835")
    assert "₹1,240" in tools.db["messages"][-1]["text"]
