import pytest

from fake_backup import make_backup
from iphone_unpack.app import App
from iphone_unpack.settings import Roots, suggestion


@pytest.fixture
def roots(tmp_path):
    for name in ("backups", "output", "copies", "data"):
        (tmp_path / name).mkdir()
    return Roots(*(str(tmp_path / n) for n in ("backups", "output", "data", "copies")))


@pytest.fixture
def answers():
    raw = suggestion()
    raw["copy"] = {"on": False, "folder": ""}
    return raw


@pytest.fixture
def app(roots, answers):
    """Set up, with one encrypted backup whose phone has its folders."""
    made = App(roots)
    folder = make_backup(roots.backups, True)
    made.settings.save_setup(answers)
    made.settings.save_device(folder.name, "Test Phone", made.settings.device_suggestion(folder.name, "Test Phone"))
    return made
