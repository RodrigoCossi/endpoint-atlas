"""--keep-credentials: the default masks secrets; the opt-in keeps them, refuses folders inside a git repository,
and marks the folder."""
import json
import os
import subprocess

import pytest

import cli
from core.har import load_capture
from tests.fixtures.builders import entry, har

TOKEN = "Bearer tok_KEEPME_1234567890"
COOKIE = "sess=cook_KEEPME_0987654321"


def _write(tmp_path, name="a.har"):
    p = tmp_path / name
    p.write_text(json.dumps(har([
        entry("https://api.shop.test/v1/stores/11?api_key=key_KEEPME_5566778899",
              req_headers={"Authorization": TOKEN, "Cookie": COOKIE}, resp_body={"id": 11, "price": 9.5}),
        entry("https://api.shop.test/v1/stores/12", req_headers={"Authorization": TOKEN},
              resp_body={"id": 12, "price": 7.0}),
    ])))
    return str(p)


def _all_text(paths):
    out = []
    for root, _, files in os.walk(paths):
        for f in files:
            with open(os.path.join(root, f), encoding="utf-8", errors="replace") as fh:
                out.append(fh.read())
    return "\n".join(out)


def test_default_masks_cookies_tokens_and_query_keys(tmp_path):
    entries, _ = load_capture(_write(tmp_path))
    text = json.dumps(entries)
    assert "tok_KEEPME" not in text and "cook_KEEPME" not in text and "key_KEEPME" not in text


def test_keep_credentials_keeps_them(tmp_path):
    entries, _ = load_capture(_write(tmp_path), keep_credentials=True)
    text = json.dumps(entries)
    assert "tok_KEEPME" in text and "cook_KEEPME" in text and "key_KEEPME" in text


def test_keep_credentials_still_masks_account_values(tmp_path):
    p = tmp_path / "acc.har"
    p.write_text(json.dumps(har([entry("https://api.shop.test/v1/me", req_headers={"Authorization": TOKEN},
                                       resp_body={"email": "someone.else@example.com", "name": "Someone Else"})])))
    text = json.dumps(load_capture(str(p), keep_credentials=True)[0])
    assert "tok_KEEPME" in text and "someone.else@example.com" not in text


def test_analyze_without_flag_writes_no_credentials(tmp_path):
    out = tmp_path / "out"
    cli.analyze(_write(tmp_path), str(out), introspect=False, log=lambda *a: None)
    assert "tok_KEEPME" not in _all_text(out) and not (out / cli.KEEP_MARKER).exists()


def test_analyze_with_flag_marks_the_folder(tmp_path):
    # The generated specs describe the calls, not the values of auth headers or cookies, so the outputs do not
    # contain them either way. What the flag changes is the capture that is read, and the folder is marked.
    out = tmp_path / "out"
    logs = []
    cli.analyze(_write(tmp_path), str(out), introspect=False, keep_credentials=True, log=logs.append)
    assert (out / cli.KEEP_MARKER).read_text(encoding="utf-8").startswith("Kept credentials")
    assert any("Kept credentials" in line for line in logs)


def test_refuses_a_folder_inside_a_git_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    with pytest.raises(SystemExit, match="inside the git repository"):
        cli.analyze(_write(tmp_path), str(repo / "out"), introspect=False, keep_credentials=True,
                    log=lambda *a: None)
    assert not (repo / "out").exists()


def test_allows_a_folder_outside_any_repository(tmp_path):
    cli.analyze(_write(tmp_path), str(tmp_path / "elsewhere" / "out"), introspect=False, keep_credentials=True,
                log=lambda *a: None)
    assert (tmp_path / "elsewhere" / "out" / cli.KEEP_MARKER).exists()
