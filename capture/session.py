"""Sessão logada: o usuário entra no site uma vez, à mão, e as capturas reaproveitam a sessão.

O estado (cookies + localStorage do Playwright) fica em ~/.config/apirev/state/<nome>.json, modo 600,
fora do repositório. Ele é credencial: nunca vai para HAR de saída sem máscara, nem para o LLM.
"""
from __future__ import annotations

import json
import os
import re
import time

STATE_DIR = os.path.expanduser("~/.config/apirev/state")


def state_path(name_or_path: str) -> str:
    """Aceita um caminho (contém / ou termina em .json) ou um nome curto (ex.: wikipedia.org)."""
    if os.sep in name_or_path or name_or_path.endswith(".json"):
        return os.path.expanduser(name_or_path)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name_or_path)
    return os.path.join(STATE_DIR, safe + ".json")


def write_state(state: dict, path: str) -> str:
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    # Cria já com 600 para não haver janela em que o arquivo fique legível por outros.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.chmod(path, 0o600)
    return path


def load_state(name_or_path: str) -> str:
    path = state_path(name_or_path)
    if not os.path.exists(path):
        raise FileNotFoundError(f"sessão não encontrada: {path} (rode 'apirev login' antes)")
    return path


def login(url: str, name: str, log=print, timeout_min: float = 15) -> str:
    """Abre o navegador com janela; o usuário faz login e fecha a janela; a sessão é salva."""
    from playwright.sync_api import sync_playwright

    path = state_path(name)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1366, "height": 900})
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")
        log("Faça o login na janela do navegador. Quando terminar, feche a aba (ou a janela).")
        deadline = time.time() + timeout_min * 60
        state = None
        try:
            # Guarda o estado a cada segundo: se o usuário fechar a janela inteira, o contexto
            # morre junto e não dá mais para pedir o estado no fim.
            while time.time() < deadline and context.pages:
                state = context.storage_state()
                context.pages[0].wait_for_timeout(1000)
            state = context.storage_state()
        except Exception:
            pass  # janela fechada no meio da espera: fica o último estado lido
        if time.time() >= deadline:
            log(f"Tempo esgotado ({timeout_min:g} min); salvando o que houver.")
        try:
            browser.close()
        except Exception:
            pass
    if not state:
        raise RuntimeError("não deu para ler a sessão do navegador")
    write_state(state, path)
    log(f"Sessão salva em {path} ({len(state.get('cookies', []))} cookies, modo 600).")
    return path
