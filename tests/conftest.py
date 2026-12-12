import pytest

from assembly import floor


@pytest.fixture(autouse=True)
def isolated_floor(tmp_path, monkeypatch):
    """Tests never report to a real Factory Floor or touch the real running totals."""
    monkeypatch.delenv("FLOOR_URL", raising=False)
    monkeypatch.setattr(floor, "STATE", tmp_path / "floor.json")
    monkeypatch.setattr(floor, "state", floor.load())
