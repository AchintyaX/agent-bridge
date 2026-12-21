import pytest


@pytest.fixture
def bridge_home(tmp_path, monkeypatch):
    """Isolated ~/.bridge for a test."""
    home = tmp_path / "bridge-home"
    home.mkdir()
    monkeypatch.setenv("BRIDGE_HOME", str(home))
    return home
