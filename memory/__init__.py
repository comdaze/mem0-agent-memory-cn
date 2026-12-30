"""长期记忆 (LongTermMemory) 与 Strands 短期记忆组装 (session)。

按需导入: 记忆服务镜像只装 mem0, 不装 strands; 只有用到
build_session_manager / build_conversation_manager 时才会导入 strands。
"""
from typing import Any

__all__ = [
    "LongTermMemory",
    "build_session_manager",
    "build_conversation_manager",
]


def __getattr__(name: str) -> Any:
    if name == "LongTermMemory":
        from .long_term import LongTermMemory

        return LongTermMemory
    if name in ("build_session_manager", "build_conversation_manager"):
        from . import session

        return getattr(session, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
