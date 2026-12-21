"""Brand migration: existing saved sessions and OAuth tokens continue to work."""
from capture import session
from llm import client


def test_new_session_path_preferred_and_legacy_read(tmp_path, monkeypatch):
    new = tmp_path / "endpoint-atlas" / "state"
    old = tmp_path / "legacy" / "state"
    old.mkdir(parents=True)
    (old / "demo.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(session, "STATE_DIR", str(new))
    monkeypatch.setattr(session, "LEGACY_STATE_DIR", str(old))
    assert session.state_path("demo") == str(new / "demo.json")
    assert session.load_state("demo") == str(old / "demo.json")
    new.mkdir(parents=True)
    (new / "demo.json").write_text("{}", encoding="utf-8")
    assert session.load_state("demo") == str(new / "demo.json")


def test_oauth_new_path_preferred_and_legacy_read(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    new = tmp_path / "new-token"
    old = tmp_path / "old-token"
    old.write_text("synthetic-token", encoding="utf-8")
    monkeypatch.setattr(client, "TOKEN_FILE", str(new))
    monkeypatch.setattr(client, "LEGACY_TOKEN_FILE", str(old))
    assert client.oauth_token() == "synthetic-token"
    new.write_text("new-synthetic-token", encoding="utf-8")
    assert client.oauth_token() == "new-synthetic-token"
