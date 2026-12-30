import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from memory_service import core  # noqa: E402


class FakeMemory:
    """内存版 LongTermMemory, 接口与 memory/long_term.py 一致。"""

    def __init__(self) -> None:
        self.rows = []

    def add(self, messages, user_id=None, agent_id=None, metadata=None, **_):
        text = messages if isinstance(messages, str) else " | ".join(m["content"] for m in messages)
        row = {"id": str(uuid.uuid4()), "memory": text, "user_id": user_id,
               "agent_id": agent_id, "metadata": metadata or {}}
        self.rows.append(row)
        return {"results": [{"id": row["id"], "memory": text, "event": "ADD"}]}

    def _mine(self, user_id, agent_id):
        return [r for r in self.rows if r["user_id"] == user_id
                and (agent_id is None or r["agent_id"] == agent_id)]

    def search(self, query, user_id=None, agent_id=None, limit=5, **_):
        return [dict(r, score=1.0) for r in self._mine(user_id, agent_id)][:limit]

    def get_all(self, user_id=None, agent_id=None, limit=100):
        return self._mine(user_id, agent_id)[:limit]

    def get(self, memory_id):
        return next((dict(r) for r in self.rows if r["id"] == memory_id), None)

    def delete(self, memory_id):
        self.rows = [r for r in self.rows if r["id"] != memory_id]


class RecordingSink:
    """记下事件, 并像 worker 一样同步交给 core.add_event_sync。"""

    def __init__(self) -> None:
        self.events = []

    async def put(self, event):
        self.events.append(event)
        core.add_event_sync(event)


@pytest.fixture
def fake():
    mem = FakeMemory()
    core.set_memory_factory(lambda: mem)
    yield mem
    core.set_memory_factory(core._default_factory)


@pytest.fixture
def anyio_backend():
    return "asyncio"
