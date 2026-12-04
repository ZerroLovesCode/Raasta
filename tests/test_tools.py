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
