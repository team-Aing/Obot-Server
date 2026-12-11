"""Standalone smoke check of a generated `obot_rag` package; run it on Python 3.10.

Usage: python -I tests/obot_runtime/py310_smoke.py OUTDIR
(OUTDIR comes from scripts/build_sample_obot_pkg.py)
Imports only stdlib, numpy, httpx, fastapi and the generated package. Exits non-zero on failure.
"""

import json
import os
import sys

import httpx

SQL = 'SELECT COUNT(*) AS n FROM "products"'
ROUTE = {"value": "search"}  # what the fake LLM answers when asked to classify a question


def fake_obot(request: httpx.Request) -> httpx.Response:
    """Fake OBot server: embeddings plus an OpenAI-shaped chat completions endpoint."""
    body = json.loads(request.content)
    if request.url.path.endswith("/embeddings"):
        data = [{"index": i, "embedding": [1.0 + i] + [0.5] * 7} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": data})
    system = body["messages"][0]["content"]
    if system.startswith("You classify"):
        text = json.dumps({"route": ROUTE["value"]})
    elif system.startswith("You write one SQLite"):
        text = json.dumps({"sql": SQL})
    else:
        text = "ANSWER"
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def load_app(outdir: str):
    """Import the generated package with fake env and transport; return (client, router module)."""
    os.environ["OBOT_LLM_KEY"] = "fake" + "-llm-" + "0001"
    os.environ["OBOT_EMBED_KEY"] = "fake" + "-embed-" + "0001"
    sys.path.insert(0, outdir)
    from obot_rag import embed_client

    embed_client.TRANSPORT = httpx.MockTransport(fake_obot)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from obot_rag import router as router_module

    app = FastAPI()
    app.include_router(router_module.router)
    return TestClient(app), router_module


def post_chat(client, path: str, message: str):
    return client.post(path, json={"message": message})


def expect(cond: bool, what: str) -> None:
    if not cond:
        raise AssertionError(what)
    print(f"ok  {what}")


def check_health(client) -> None:
    r = client.get("/obot/health")
    expect(r.status_code == 200 and r.json()["status"] == "ok", "health 200")


def check_doc_chat(client) -> None:
    r = post_chat(client, "/obot/rag/products/chat", "which earbuds?")
    expect(r.status_code == 200, f"doc chat 200 (got {r.status_code} {r.text[:100]})")
    expect(r.json()["answer"] == "ANSWER" and bool(r.json()["sources"]), "doc chat has sources")


def check_bot_chat(client) -> None:
    r = post_chat(client, "/obot/bots/helper/chat", "how many stores?")
    expect(r.status_code == 200, f"bot chat 200 (got {r.status_code} {r.text[:100]})")


def check_aggregate(client) -> None:
    ROUTE["value"] = "aggregate"
    r = post_chat(client, "/obot/rag/products/chat", "how many products?")
    ROUTE["value"] = "search"
    expect(r.status_code == 200, f"aggregate chat 200 (got {r.status_code} {r.text[:100]})")
    expect(r.json()["sources"] == [], "aggregate answer came from SQL (no sources)")


def check_limits(client) -> None:
    r = post_chat(client, "/obot/rag/products/chat", "x" * 1001)
    expect(r.status_code == 422, "1001-char message is 422")


def check_sql_denials(router_module) -> None:
    from obot_rag import sql_agent

    db = sql_agent.Database([router_module.DOCS["products"]])
    expect(db.run(SQL)[0]["n"] == 3, "SELECT runs")
    for bad in (
        'DELETE FROM "products"',
        "PRAGMA table_info(products)",
        "ATTACH ':memory:' AS other",
        "SELECT 1) ; SELECT (1",
        "SELECT zeroblob(10)",
    ):
        try:
            db.run(bad)
        except sql_agent.SQLError:
            print(f"ok  denied: {bad}")
        else:
            raise AssertionError(f"not denied: {bad}")


def main() -> None:
    assert sys.version_info[:2] == (3, 10), f"expected Python 3.10, got {sys.version}"
    client, router_module = load_app(sys.argv[1])
    check_health(client)
    check_doc_chat(client)
    check_bot_chat(client)
    check_aggregate(client)
    check_limits(client)
    check_sql_denials(router_module)
    print("py310 smoke OK")


if __name__ == "__main__":
    main()
