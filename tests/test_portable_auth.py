"""Offline configuration and saved-credential preservation regressions."""
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.vendor import teams_auth


def test_private_tenant_and_environment_precedence(tmp_path, monkeypatch):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"m365": {"tenant_id": "tenant.example.org"}}))
    monkeypatch.setenv("KIRO_CREW_PRIVATE_CONFIG", str(config))
    monkeypatch.delenv("M365_TENANT_ID", raising=False)
    assert teams_auth._configured_tenant_id() == "tenant.example.org"
    monkeypatch.setenv("M365_TENANT_ID", "common")
    assert teams_auth._configured_tenant_id() == "common"


@pytest.mark.parametrize("value", ["https://tenant.example.org", "../common", "common?x=y", [], None])
def test_invalid_tenant_is_not_used(tmp_path, monkeypatch, value):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"m365": {"tenant_id": value}}))
    monkeypatch.setenv("KIRO_CREW_PRIVATE_CONFIG", str(config))
    monkeypatch.delenv("M365_TENANT_ID", raising=False)
    assert teams_auth._configured_tenant_id() == ""


def test_missing_tenant_preserves_valid_saved_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(teams_auth, "DEFAULT_TENANT_ID", "")
    provider = teams_auth.TeamsBearerProvider(tmp_path)
    saved = {"token": "offline-fixture"}
    monkeypatch.setattr(provider, "_load_saved", lambda: saved)
    monkeypatch.setattr(provider, "probe_validity", lambda _: True)
    assert provider.get_credential() is saved


def test_missing_tenant_never_opens_browser_or_deletes_saved_file(tmp_path, monkeypatch):
    monkeypatch.setattr(teams_auth, "DEFAULT_TENANT_ID", "")
    provider = teams_auth.TeamsBearerProvider(tmp_path)
    provider._token_file.write_text("offline-fixture")
    monkeypatch.setattr(provider, "_load_saved", lambda: None)
    browser = Mock(side_effect=AssertionError("a browser must not open"))
    monkeypatch.setattr(provider, "_load_from_chrome", browser)
    monkeypatch.setattr(provider, "_capture_via_playwright", browser)
    with pytest.raises(RuntimeError, match="Configure M365_TENANT_ID"):
        provider.get_credential()
    with pytest.raises(RuntimeError, match="Configure M365_TENANT_ID"):
        provider.refresh()
    browser.assert_not_called()
    assert provider._token_file.read_text() == "offline-fixture"


def test_html_render_uses_portable_theme_and_explicit_override(tmp_path, monkeypatch):
    from backend import content
    python = tmp_path / "python"
    python.touch()
    monkeypatch.setattr(content, "FORGE_PY", python)
    calls = []
    monkeypatch.setattr(content, "_run", lambda args: (calls.append(args) or (True, "")))
    monkeypatch.delenv("PRESENTATION_THEME", raising=False)
    content._render("html", tmp_path / "deck.json", None, tmp_path / "deck.html")
    assert calls[-1][calls[-1].index("--theme") + 1] == "light"
    monkeypatch.setenv("PRESENTATION_THEME", "dark")
    content._render("html", tmp_path / "deck.json", None, tmp_path / "deck.html")
    assert calls[-1][calls[-1].index("--theme") + 1] == "dark"


def test_existing_deployment_topic_survives_fallback_change(tmp_path):
    import sqlite3
    from backend import db, routes
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA)
    conn.execute("INSERT INTO channels (name, streams, created_at) VALUES (?, ?, ?)",
                 ("Existing", json.dumps(["private-custom-topic"]), "2026-01-01T00:00:00Z"))
    allowed = db.active_streams(conn)
    assert "private-custom-topic" in allowed
    edited = routes._channel_values({"streams": ["private-custom-topic", "unknown-new-topic"]},
                                    creating=False, allowed_streams=allowed)
    assert json.loads(edited["streams"]) == ["private-custom-topic"]
    conn.close()
