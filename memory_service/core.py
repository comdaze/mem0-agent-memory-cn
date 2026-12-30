"""记忆服务核心: 请求身份 + Mem0 单例 + 记忆操作。

REST API、MCP 工具和后台 worker 共用这里的逻辑。所有 mem0 调用都是同步的
(会调 LLM / 数据库), 一律放到线程里执行, 不阻塞事件循环。
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("memory-service")

# user_id / agent_id / session_id / event_id 只允许常见安全字符
ID_PATTERN = re.compile(r"^[A-Za-z0-9._@:\-]{1,128}$")

MAX_LIMIT = 20
MAX_CONTENT_CHARS = 8000          # 单条 remember 内容
MAX_EVENT_CHARS = 32000           # 一个事件里所有消息的总字符数
MAX_EVENT_MESSAGES = 50
ALLOWED_ROLES = {"user", "assistant"}


# --------------------------------------------------------------------------- #
# 请求身份 (鉴权中间件写入)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Identity:
    user_id: str
    agent_id: Optional[str] = None


_identity: contextvars.ContextVar[Optional[Identity]] = contextvars.ContextVar(
    "memory_identity", default=None
)


class IdentityError(Exception):
    """请求里没有可用的调用方身份。"""


class ValidationError(ValueError):
    """请求内容不合法, 消息可以安全地返回给调用方。"""


def set_identity(identity: Optional[Identity]) -> contextvars.Token:
    return _identity.set(identity)


def reset_identity(token: contextvars.Token) -> None:
    _identity.reset(token)


def current_identity() -> Identity:
    ident = _identity.get()
    if ident is None:
        raise IdentityError("missing caller identity")
    return ident


def valid_id(value: Optional[str]) -> bool:
    return bool(value) and bool(ID_PATTERN.match(value))


# --------------------------------------------------------------------------- #
# Mem0 单例 (懒加载)
# --------------------------------------------------------------------------- #
MemoryFactory = Callable[[], Any]


def _default_factory():
    from memory.long_term import LongTermMemory

    return LongTermMemory()


_factory: MemoryFactory = _default_factory
_memory = None
_memory_lock = threading.Lock()


def set_memory_factory(factory: MemoryFactory) -> None:
    """测试用: 替换 LongTermMemory 的构造方式。"""
    global _factory, _memory
    _factory = factory
    _memory = None


def get_memory_sync():
    global _memory
    if _memory is None:
        with _memory_lock:
            if _memory is None:
                _memory = _factory()
    return _memory


async def get_memory():
    return await asyncio.to_thread(get_memory_sync)


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def clamp_limit(limit: Any, default: int = 5) -> int:
    try:
        value = int(limit) if limit is not None else default
    except (TypeError, ValueError):
        raise ValidationError("limit 必须是整数")
    return max(1, min(value, MAX_LIMIT))


def validate_messages(messages: Any) -> List[Dict[str, str]]:
    if not isinstance(messages, list) or not messages:
        raise ValidationError("messages 必须是非空数组")
    if len(messages) > MAX_EVENT_MESSAGES:
        raise ValidationError(f"messages 最多 {MAX_EVENT_MESSAGES} 条")
    clean: List[Dict[str, str]] = []
    total = 0
    for m in messages:
        if not isinstance(m, dict):
            raise ValidationError("每条消息必须是对象")
        role, content = m.get("role"), m.get("content")
        if role not in ALLOWED_ROLES:
            raise ValidationError("role 只能是 user 或 assistant")
        if not isinstance(content, str) or not content.strip():
            raise ValidationError("content 必须是非空字符串")
        total += len(content)
        clean.append({"role": role, "content": content})
    if total > MAX_EVENT_CHARS:
        raise ValidationError(f"消息总长度超过 {MAX_EVENT_CHARS} 字符")
    return clean


# --------------------------------------------------------------------------- #
# 操作 (都以当前请求身份为准)
# --------------------------------------------------------------------------- #
def _shape(hit: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": hit.get("id"),
        "memory": hit.get("memory") or hit.get("text") or "",
        "score": hit.get("score"),
        "created_at": hit.get("created_at"),
    }


async def retrieve(query: str, limit: Any = 5, threshold: Optional[float] = 0.0) -> List[Dict[str, Any]]:
    ident = current_identity()
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("query 不能为空")
    mem = await get_memory()
    hits = await asyncio.to_thread(
        mem.search,
        query=query,
        user_id=ident.user_id,
        agent_id=ident.agent_id,
        limit=clamp_limit(limit),
        threshold=threshold,
    )
    return [_shape(h) for h in hits or []]


async def list_memories(limit: Any = 100) -> List[Dict[str, Any]]:
    ident = current_identity()
    try:
        n = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        raise ValidationError("limit 必须是整数")
    mem = await get_memory()
    rows = await asyncio.to_thread(
        mem.get_all, user_id=ident.user_id, agent_id=ident.agent_id, limit=n
    )
    return [_shape(r) for r in rows or []]


async def delete_memory(memory_id: str) -> bool:
    """只删当前用户自己的记忆。返回是否删除。"""
    ident = current_identity()
    if not valid_id(memory_id):
        raise ValidationError("memory_id 不合法")
    mem = await get_memory()
    # 按 ID 直接取出再核对归属 (S3 Vectors 上 get_all 要扫全索引, 不能用来做这件事)
    row = await asyncio.to_thread(mem.get, memory_id)
    if not owns(row, ident.user_id, ident.agent_id):
        return False
    await asyncio.to_thread(mem.delete, memory_id=memory_id)
    return True


def owns(row: Optional[Dict[str, Any]], user_id: str, agent_id: Optional[str]) -> bool:
    """记忆是否属于该用户 (以及给定的 agent 维度)。"""
    if not row or row.get("user_id") != user_id:
        return False
    return agent_id is None or row.get("agent_id") == agent_id


def add_event_sync(event: Dict[str, Any]) -> Dict[str, Any]:
    """worker 用: 把一个对话事件交给 mem0 抽取事实。身份取自事件本身。"""
    user_id = event.get("user_id")
    agent_id = event.get("agent_id") or None
    if not valid_id(user_id) or (agent_id and not valid_id(agent_id)):
        raise ValidationError("事件里的身份字段不合法")
    messages = validate_messages(event.get("messages"))
    metadata = {"event_id": event.get("event_id")}
    if event.get("session_id"):
        metadata["session_id"] = event["session_id"]
    mem = get_memory_sync()
    return mem.add(messages=messages, user_id=user_id, agent_id=agent_id, metadata=metadata)
