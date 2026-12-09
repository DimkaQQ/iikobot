import pytest


@pytest.fixture(autouse=True)
def _history_db_in_tmp(tmp_path, monkeypatch):
    """База истории в тестах — во временной папке, а не в data/ проекта."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "history.db"))
    # журнал безопасности тоже во временной папке
    monkeypatch.setenv("SECURITY_LOG", str(tmp_path / "security.log"))
    import logging
    logging.getLogger("iikobot.security").handlers.clear()
