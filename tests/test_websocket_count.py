"""A connection recorded both in the HAR (recent Playwright) and in <har>.ws.json counts once."""
import json

from core.har import load_capture
from tests.fixtures.builders import entry, har


def _ws_entry(url):
    e = entry(url)
    e["_webSocketMessages"] = [{"type": "receive", "time": 1.0, "opcode": 1, "data": '{"type": "hi"}'}]
    return e


def _sidecar(url):
    return {"url": url, "frames": [{"dir": "received", "t": 0, "size": 14, "text": '{"type": "hi"}'}], "dropped": 0}


def _load(tmp_path, in_har, in_sidecar, name="a.har"):
    p = tmp_path / name
    p.write_text(json.dumps(har([_ws_entry(u) for u in in_har])))
    if in_sidecar:
        (tmp_path / (name + ".ws.json")).write_text(json.dumps({"version": 1, "sockets": [_sidecar(u) for u in in_sidecar]}))
    return str(p)


def test_connections_in_both_places_count_once(tmp_path):
    p = _load(tmp_path, ["wss://x.com/ws"] * 3, ["wss://x.com/ws"] * 3)
    sockets = load_capture(p)[1]
    assert len(sockets) == 3 and sum(len(s["frames"]) for s in sockets) == 3


def test_har_only_connections_are_kept(tmp_path):
    assert len(load_capture(_load(tmp_path, ["wss://x.com/ws"] * 2, []))[1]) == 2
    p = _load(tmp_path, ["wss://x.com/ws", "wss://x.com/popup"], ["wss://x.com/ws"], "b.har")
    assert sorted(s["url"] for s in load_capture(p)[1]) == ["wss://x.com/popup", "wss://x.com/ws"]


def test_two_captures_of_the_same_site_add_up(tmp_path):
    a = _load(tmp_path, ["wss://x.com/ws"], ["wss://x.com/ws"])
    b = _load(tmp_path, ["wss://x.com/ws"], ["wss://x.com/ws"], "b.har")
    assert len(load_capture([a, b])[1]) == 2
