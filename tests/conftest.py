import pytest
from test_storage import server as server


@pytest.fixture(autouse=True)
def isolated_builtin_update_channel(monkeypatch, tmp_path):
    # Tests never depend on the public production feed. Explicit local sources still work.
    monkeypatch.setattr("fresh_storage.updates.BUILTIN_CHANNEL", tmp_path / "not-published-here.json")
