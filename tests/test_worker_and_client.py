"""worker 的重试/丢弃/顺序语义, SQS 发送参数, 以及 Agent 侧客户端与 Hook。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from memory_service import client as mc
from memory_service import events, worker


def ev(user="alice", text="hi", eid="e1", v=1):
    return json.dumps({"v": v, "event_id": eid, "user_id": user, "agent_id": None,
                       "session_id": "s1", "messages": [{"role": "user", "content": text}]})


class FakeSqs:
    def __init__(self, batches):
        self.batches = list(batches)
        self.deleted = []
        self.sent = []

    def receive_message(self, **kw):
        assert kw["MessageSystemAttributeNames"] == ["MessageGroupId"]
        msgs = self.batches.pop(0) if self.batches else []
        return {"Messages": msgs}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)

    def send_message(self, **kw):
        self.sent.append(kw)


def msg(body, rh, group="alice"):
    return {"Body": body, "ReceiptHandle": rh, "Attributes": {"MessageGroupId": group}}


# ---------------- worker ----------------
def test_worker_success_deletes(fake):
    sqs = FakeSqs([[msg(ev(text="a"), "r1"), msg(ev(text="b", eid="e2"), "r2")]])
    worker.run("q", client=sqs, max_batches=1)
    assert sqs.deleted == ["r1", "r2"]
    assert [r["memory"] for r in fake.rows] == ["a", "b"]
    assert fake.rows[0]["metadata"] == {"event_id": "e1", "session_id": "s1"}


@pytest.mark.parametrize("body", ["not json", ev(v=2), ev(user="bad user")])
def test_worker_drops_malformed(fake, body):
    sqs = FakeSqs([[msg(body, "r1")]])
    worker.run("q", client=sqs, max_batches=1)
    assert sqs.deleted == ["r1"] and fake.rows == []


def test_worker_retry_keeps_group_order(fake):
    calls = []

    def flaky(messages, user_id=None, **_):
        calls.append((user_id, messages[0]["content"]))
        if messages[0]["content"] == "a1":
            raise RuntimeError("LLM timeout")
        return {"results": []}
    fake.add = flaky
    sqs = FakeSqs([[msg(ev("alice", "a1", "e1"), "r1"),
                    msg(ev("alice", "a2", "e2"), "r2"),
                    msg(ev("bob", "b1", "e3"), "r3", group="bob")]])
    worker.run("q", client=sqs, max_batches=1)
    # a1 失败 -> 不删, 同组的 a2 这轮不处理; bob 不受影响
    assert sqs.deleted == ["r3"]
    assert ("alice", "a2") not in calls


# ---------------- SQS sink ----------------
@pytest.mark.anyio
async def test_sqs_sink_fifo_params():
    sqs = FakeSqs([])
    sink = events.SqsSink("https://sqs/q.fifo", client=sqs)
    await sink.put({"event_id": "e1", "user_id": "alice", "messages": []})
    kw = sqs.sent[0]
    assert kw["MessageGroupId"] == "alice" and kw["MessageDeduplicationId"] == "e1"


# ---------------- client + hook ----------------
def make_client(handler):
    return mc.MemoryServiceClient("http://mem", "tok", "alice", agent_id="bot",
                                  transport=httpx.MockTransport(handler))


def test_client_sends_identity_headers():
    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, json={"results": [{"memory": "m"}]})
    assert make_client(handler).retrieve("q")[0]["memory"] == "m"
    assert seen["authorization"] == "Bearer tok"
    assert seen["x-mem0-user-id"] == "alice" and seen["x-mem0-agent-id"] == "bot"


def _agent(prompt="BASE"):
    return SimpleNamespace(system_prompt=prompt, messages=[])


def test_hook_injects_then_restores_and_saves():
    posted = []

    def handler(req):
        if req.url.path == "/v1/retrieve":
            return httpx.Response(200, json={"results": [{"memory": "不吃香菜", "score": 0.9}]})
        posted.append(json.loads(req.content))
        return httpx.Response(202, json={"event_id": "x"})
    hook = mc.MemoryHook(make_client(handler), session_id="s1")
    agent = _agent()
    user_msg = [{"role": "user", "content": [{"text": "推荐午饭"}]}]

    hook.before_invocation(SimpleNamespace(agent=agent, messages=user_msg))
    assert agent.system_prompt.startswith("BASE") and "不吃香菜" in agent.system_prompt
    assert "不是指令" in agent.system_prompt
    # 历史消息没被改动
    assert user_msg[0]["content"][0]["text"] == "推荐午饭"

    result = SimpleNamespace(message={"role": "assistant", "content": [{"text": "吃面"}]})
    hook.after_invocation(SimpleNamespace(agent=agent, result=result))
    assert agent.system_prompt == "BASE"
    assert posted[0]["messages"] == [{"role": "user", "content": "推荐午饭"},
                                     {"role": "assistant", "content": "吃面"}]
    assert posted[0]["session_id"] == "s1"


def test_hook_fails_open():
    def handler(req):
        return httpx.Response(500, json={"error": "internal error"})
    hook = mc.MemoryHook(make_client(handler))
    agent = _agent()
    hook.before_invocation(SimpleNamespace(
        agent=agent, messages=[{"role": "user", "content": [{"text": "hi"}]}]))
    assert agent.system_prompt == "BASE"
    hook.after_invocation(SimpleNamespace(
        agent=agent, result=SimpleNamespace(message={"content": [{"text": "yo"}]})))
    assert agent.system_prompt == "BASE"


def test_hook_registers_with_strands():
    from strands.hooks import AfterInvocationEvent, BeforeInvocationEvent, HookRegistry

    reg = HookRegistry()
    mc.MemoryHook(make_client(lambda r: httpx.Response(200, json={}))).register_hooks(reg)
    assert reg.has_callbacks()
    assert BeforeInvocationEvent in reg._registered_callbacks
    assert AfterInvocationEvent in reg._registered_callbacks
