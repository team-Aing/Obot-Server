"""Settings read from the server .env (spec F-17)."""

from pathlib import Path

from app.config import Settings


def test_empty_value_falls_back_to_default(monkeypatch):
    # `OBOT_FILL_MODEL=` left empty in .env sent model "" to Claude, which answered 400
    names = ("OBOT_FILL_MODEL", "MAX_UPLOAD_MB", "MAX_USER_UPLOAD_MB", "STORAGE_DIR")
    for name in (*names, "GITHUB_APP_NAME", "FRONTEND_BASE_URL"):
        monkeypatch.setenv(name, "")
    cfg = Settings()
    assert cfg.obot_fill_model == "claude-sonnet-5-5"
    assert cfg.max_upload_mb == 50
    assert cfg.max_user_upload_mb == 100
    assert cfg.storage_dir == Path("storage")  # not "." (the working directory)
    assert cfg.github_app_name == "obot"
    assert cfg.frontend_base_url == "http://localhost:3000"


def test_set_value_wins(monkeypatch):
    monkeypatch.setenv("OBOT_FILL_MODEL", "claude-opus-5-5")
    assert Settings().obot_fill_model == "claude-opus-5-5"
