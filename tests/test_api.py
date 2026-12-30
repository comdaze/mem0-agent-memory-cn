"""REST API + MCP 挂载: 鉴权、身份隔离、异步写入、错误不外泄。"""
from __future__ import annotations

import json

import httpx
import pytest

from memory_service import api
from tests.conftest import RecordingSink

TOKEN = "test-token"
pytestmark = pytest.mark.anyio


@pytest.fixture
def sink():
    return RecordingSink()


@pytest.fixture
async def client(fake, sink):
    app = api.build_app(token=TOKEN, sink=sink, mcp_enabled=True)
    inner = app.app
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


def H(user="alice", token=TOKEN, agent=None):
    h = {"Accept": "application/json, text/event-stream"}
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    if user is not None:
        h["X-Mem0-User-Id"] = user
    if agent:
        h["X-Mem0-Agent-Id"] = agent
    return h


async def add(client, text, user="alice"):
    r = await client.post("/v1/events", headers=H(user),
                          json={"messages": [{"role": "user", "content": text}]})
    assert r.status_code == 202, r.text
    return r.json()["event_id"]


# ---------------- 鉴权 ----------------
async def test_health_no_auth(client):
    assert (await client.get("/health")).status_code == 200


@pytest.mark.parametrize("path", ["/v1/retrieve", "/mcp"])
async def test_bad_token_rejected(client, path):
    r = await client.post(path, headers=H(token="nope"), json={})
    assert r.status_code == 401


async def test_missing_user_rejected(client):
    r = await client.post("/v1/retrieve", headers=H(user=None), json={"query": "x"})
    assert r.status_code == 400


async def test_bad_user_chars_rejected(client):
    r = await client.post("/v1/retrieve", headers=H(user="a b;drop"), json={"query": "x"})
    assert r.status_code == 400


def test_refuses_to_start_without_token(fake):
    with pytest.raises(ValueError):
        api.build_app(token="", sink=RecordingSink(), mcp_enabled=False)


# ---------------- REST ----------------
async def test_events_are_async_and_scoped(client, sink):
    eid = await add(client, "alice likes tea")
    ev = sink.events[0]
    assert ev["event_id"] == eid and ev["user_id"] == "alice" and ev["v"] == 1


async def test_body_cannot_override_identity(client, sink):
    r = await client.post("/v1/events", headers=H("alice"), json={
        "user_id": "bob", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 202
    assert sink.events[0]["user_id"] == "alice"


async def test_client_event_id_is_kept(client, sink):
    r = await client.post("/v1/events", headers=H(), json={
        "event_id": "evt-1", "messages": [{"role": "user", "content": "x"}]})
    assert r.json()["event_id"] == "evt-1"


@pytest.mark.parametrize("body", [
    {},
    {"messages": []},
    {"messages": [{"role": "system", "content": "x"}]},
    {"messages": [{"role": "user", "content": ""}]},
    {"messages": [{"role": "user", "content": "x" * 40000}]},
    {"messages": [{"role": "user", "content": "x"}], "session_id": "bad id"},
])
async def test_event_validation(client, body):
    r = await client.post("/v1/events", headers=H(), json=body)
    assert r.status_code == 400


async def test_users_are_isolated(client):
    await add(client, "alice likes tea", "alice")
    await add(client, "bob likes coffee", "bob")
    r = await client.post("/v1/retrieve", headers=H("alice"), json={"query": "likes"})
    assert [x["memory"] for x in r.json()["results"]] == ["alice likes tea"]


async def test_agent_scope(client):
    await client.post("/v1/events", headers=H("alice", agent="hr"),
                      json={"messages": [{"role": "user", "content": "hr fact"}]})
    await client.post("/v1/events", headers=H("alice", agent="it"),
                      json={"messages": [{"role": "user", "content": "it fact"}]})
    r = await client.post("/v1/retrieve", headers=H("alice", agent="hr"), json={"query": "f"})
    assert [x["memory"] for x in r.json()["results"]] == ["hr fact"]


async def test_limit_is_capped(client, fake):
    for i in range(30):
        await add(client, f"fact {i}")
    r = await client.post("/v1/retrieve", headers=H(), json={"query": "f", "limit": 999})
    assert len(r.json()["results"]) == 20


async def test_list_and_delete_own_only(client, fake):
    await add(client, "bob secret", "bob")
    mid = fake.rows[0]["id"]
    assert (await client.delete(f"/v1/memories/{mid}", headers=H("alice"))).status_code == 404
    assert len(fake.rows) == 1
    assert (await client.delete(f"/v1/memories/{mid}", headers=H("bob"))).status_code == 200
    assert fake.rows == []
    r = await client.get("/v1/memories", headers=H("bob"))
    assert r.json()["results"] == []


async def test_internal_error_not_leaked(client, fake):
    def boom(**_):
        raise RuntimeError("postgresql://postgres:SECRET@host/db")
    fake.search = boom
    r = await client.post("/v1/retrieve", headers=H(), json={"query": "x"})
    assert r.status_code == 500 and "SECRET" not in r.text


# ---------------- MCP ----------------
async def mcp_call(client, name, args, user="alice"):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    r = await client.post("/mcp", headers={**H(user), "Content-Type": "application/json"}, json=body)
    assert r.status_code == 200, r.text
    return r.json()["result"]["content"][0]["text"]


async def test_mcp_tools_have_no_user_param(client):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    r = await client.post("/mcp", headers={**H(), "Content-Type": "application/json"}, json=body)
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    assert set(tools) == {"remember", "recall", "forget"}
    for t in tools.values():
        assert "user_id" not in t["inputSchema"].get("properties", {})


async def test_mcp_remember_goes_through_queue(client, sink):
    out = json.loads(await mcp_call(client, "remember", {"content": "likes jazz"}))
    assert out["accepted"] and sink.events[0]["user_id"] == "alice"


async def test_mcp_cannot_forget_others(client, fake):
    await add(client, "bob secret", "bob")
    mid = fake.rows[0]["id"]
    assert "未找到" in await mcp_call(client, "forget", {"memory_id": mid}, user="alice")
    assert len(fake.rows) == 1


async def test_mcp_error_not_leaked(client, fake):
    def boom(**_):
        raise RuntimeError("SECRET")
    fake.search = boom
    out = await mcp_call(client, "recall", {"query": "x"})
    assert "SECRET" not in out and "内部错误" in out


# ---------------- 独立 MCP 服务 (python -m mcp_server.server) ----------------
async def test_standalone_mcp_server(fake):
    from mcp_server import server as mcp_server

    app = mcp_server.build_app(token=TOKEN, sink=RecordingSink())
    inner = app.app
    async with inner.router.lifespan_context(inner):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            # 只有 MCP, 没有 REST
            r = await c.post("/v1/retrieve", headers=H(), json={"query": "x"})
            assert r.status_code == 404
            out = json.loads(await mcp_call(c, "remember", {"content": "likes jazz"}))
            assert out["accepted"]
            assert "likes jazz" in await mcp_call(c, "recall", {"query": "jazz"})
