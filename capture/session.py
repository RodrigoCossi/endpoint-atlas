"""Logged-in session: the user logs in to the site once, by hand, and captures reuse the session.

The state (Playwright cookies + localStorage) lives in ~/.config/endpoint-atlas/state/<name>.json, mode 600,
outside the repository. It is a credential: it never goes into an output HAR unmasked, nor to the LLM.
"""
from __future__ import annotations

import json
import os
import re
import time

STATE_DIR = os.path.expanduser("~/.config/endpoint-atlas/state")
LEGACY_STATE_DIR = os.path.expanduser("~/.config/apirev/state")  # read-only compatibility


def state_path(name_or_path: str) -> str:
    """Accepts a path (contains / or ends in .json) or a short name (e.g. wikipedia.org)."""
    if os.sep in name_or_path or name_or_path.endswith(".json"):
        return os.path.expanduser(name_or_path)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name_or_path)
    return os.path.join(STATE_DIR, safe + ".json")


def write_state(state: dict, path: str) -> str:
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    # Create it with 600 right away so there is no window where others can read the file.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.chmod(path, 0o600)
    return path


def load_state(name_or_path: str) -> str:
    path = state_path(name_or_path)
    if not os.path.exists(path) and os.sep not in name_or_path and not name_or_path.endswith(".json"):
        legacy = os.path.join(LEGACY_STATE_DIR, os.path.basename(path))
        if os.path.isfile(legacy):
            return legacy
    if not os.path.exists(path):
        raise FileNotFoundError(f"session not found: {path} (run 'endpoint-atlas login' first)")
    return path


def login(url: str, name: str, log=print, timeout_min: float = 15) -> str:
    """Opens a visible browser; the user logs in and closes the window; the session is saved."""
    from playwright.sync_api import sync_playwright

    path = state_path(name)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1366, "height": 900})
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")
        log("Log in in the browser window. When done, close the tab (or the window).")
        deadline = time.time() + timeout_min * 60
        state = None
        try:
            # Save the state every second: if the user closes the whole window, the context
            # dies with it and the state can no longer be requested at the end.
            while time.time() < deadline and context.pages:
                state = context.storage_state()
                context.pages[0].wait_for_timeout(1000)
            state = context.storage_state()
        except Exception:
            pass  # window closed while waiting: keep the last state read
        if time.time() >= deadline:
            log(f"Timed out ({timeout_min:g} min); saving whatever is there.")
        try:
            browser.close()
        except Exception:
            pass
    if not state:
        raise RuntimeError("could not read the session from the browser")
    write_state(state, path)
    log(f"Session saved to {path} ({len(state.get('cookies', []))} cookies, mode 600).")
    return path
