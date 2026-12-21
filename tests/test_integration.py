"""Ponta a ponta com navegador de verdade (Chromium headless) contra um site local.

Roda com o resto da suíte; pule com `pytest -m "not browser"` se não houver Chromium instalado.
"""
import json
import os

import pytest
import yaml
from openapi_spec_validator import validate

import cli
from capture.playwright_explorer import capture
from tests.fixtures.demo_site import Handler, serve

pytestmark = pytest.mark.browser


def test_capture_and_analyze_local_site(tmp_path):
    url, srv = serve()
    Handler.visited.clear()
    try:
        profile = {"start": url, "steps": [
            {"goto": "/"},
            {"scroll": 1},
            {"follow_links": {"pattern": r"/(story|secret)/\d+$", "max": 4, "scroll": 1}},
            {"goto": "/secret/2"},
        ]}
        har = str(tmp_path / "demo.har")
        result = capture(url, har, profile, log=lambda *a: None)
    finally:
        srv.shutdown()

    assert result["blocked"] is None
    # robots.txt: nenhuma página /secret foi visitada
    assert not any(p.startswith("/secret") for p in Handler.visited)

    out = tmp_path / "out"
    res = cli.analyze(har, str(out), introspect=True, log=lambda *a: None, domain="127.0.0.1")
    host = os.path.basename(next(w for w in res["written"] if "openapi-" in w))
    doc = yaml.safe_load(open(out / host))
    validate(doc)
    op = doc["paths"]["/api/v1/stories/{storyId}"]["get"]
    assert op["security"] == [{"bearerAuth": []}]
    sch = op["responses"]["200"]["content"]["application/json"]["schema"]
    assert sch["properties"]["published"]["format"] == "date-time"

    gql_dir = next(d for d in os.listdir(out) if d.startswith("graphql-"))
    sdl = open(out / gql_dir / "schema.partial.graphql").read()
    assert "introspecção recusada" in sdl
    assert "feed(first: Int!): [Story]" in sdl
    assert "trending: [Story]  # ← resposta" in sdl
    persisted = json.load(open(out / gql_dir / "persisted_queries.json"))
    assert persisted[0]["operationName"] == "Trending"

    report = open(out / "report.html").read()
    assert "Trending" in report and "/api/v1/stories/{storyId}" in report
    assert "tok_ABC123456789" not in report
