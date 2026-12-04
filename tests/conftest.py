import pytest

import tools


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """Every test starts from seed.json in a temp file, so the real data/db.json is never touched."""
    monkeypatch.setattr(tools, "DB", tmp_path / "db.json")
    tools.reset()
