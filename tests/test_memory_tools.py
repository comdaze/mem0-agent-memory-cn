"""原项目 agents/memory_tools.py: forget 只能删本人的记忆。"""
from __future__ import annotations

from agents.memory_tools import build_memory_tools
from tests.conftest import FakeMemory


class FakeLTM:
    """LongTermMemory 的接口子集, 底层用 FakeMemory。"""

    def __init__(self) -> None:
        self.mem = FakeMemory()

    def add(self, messages, user_id=None, agent_id=None, **_):
        return self.mem.add(messages, user_id=user_id, agent_id=agent_id)

    def get_all(self, user_id=None, agent_id=None, limit=100):
        return self.mem.get_all(user_id=user_id, agent_id=agent_id, limit=limit)

    def get(self, memory_id):
        return self.mem.get(memory_id)

    def delete(self, memory_id):
        self.mem.delete(memory_id)


def _forget(ltm, user_id, agent_id=None):
    tools = {t.tool_name: t for t in build_memory_tools(ltm, user_id=user_id, agent_id=agent_id)}
    return tools["forget"]


def test_cannot_forget_other_users_memory():
    ltm = FakeLTM()
    mid = ltm.add("bob secret", user_id="bob")["results"][0]["id"]
    out = _forget(ltm, "alice")(memory_id=mid)
    assert "未找到" in out
    assert len(ltm.mem.rows) == 1


def test_can_forget_own_memory():
    ltm = FakeLTM()
    mid = ltm.add("alice fact", user_id="alice")["results"][0]["id"]
    out = _forget(ltm, "alice")(memory_id=mid)
    assert "已删除" in out
    assert ltm.mem.rows == []


def test_agent_scope_is_respected():
    ltm = FakeLTM()
    mid = ltm.add("hr fact", user_id="alice", agent_id="hr")["results"][0]["id"]
    assert "未找到" in _forget(ltm, "alice", agent_id="it")(memory_id=mid)
    assert len(ltm.mem.rows) == 1
