"""记忆服务的 MCP 工具层 (可选)。

主路径是 REST API + Strands Hook (memory_service/)。这里的工具只给
"用户明确要求记住 / 忘掉" 这类场景, 由 memory_service.api 挂在 /mcp 下,
和 REST API 共用鉴权、身份隔离和事件队列。

工具参数里没有 user_id: 身份只来自鉴权中间件, 模型无法冒充别的用户。
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from memory_service import core
from memory_service.events import EventSink

log = logging.getLogger("memory-service.mcp")


def _safe_error(action: str, exc: Exception) -> str:
    # 详细错误只进日志, 不回给模型, 避免泄露连接串 / 库表信息
    if isinstance(exc, core.IdentityError):
        return f"{action}失败: 请求没有调用方身份。"
    if isinstance(exc, core.ValidationError):
        return f"{action}失败: {exc}"
    log.exception("%s failed", action)
    return f"{action}失败: 服务内部错误。"


def _transport_security() -> TransportSecuritySettings:
    """Host 头校验。服务在 ALB / Gateway 后面, 鉴权靠 bearer token;
    设置 MCP_ALLOWED_HOSTS (逗号分隔) 时才开启 Host 白名单。"""
    hosts = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def create_mcp(sink: EventSink) -> FastMCP:
    """每次新建一个 FastMCP 实例 (它的 session manager 只能启动一次)。"""
    m = FastMCP(
        "mem0-memory",
        instructions=(
            "Long-term memory for the current user. Relevant memories are already "
            "injected automatically each turn. Use `remember` only when the user "
            "explicitly asks you to remember something, `forget` when they ask to "
            "delete a memory, `recall` for an extra targeted lookup."
        ),
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(),
    )

    @m.tool()
    async def remember(content: str) -> str:
        """把用户明确要求记住的信息写入长期记忆 (异步抽取, 稍后可检索到)。

        Args:
            content: 需要记住的原始文本。
        """
        try:
            ident = core.current_identity()
            content = (content or "").strip()
            if not content:
                return "内容为空, 未写入。"
            if len(content) > core.MAX_CONTENT_CHARS:
                return f"内容过长 (>{core.MAX_CONTENT_CHARS} 字符), 请先摘要再写入。"
            event_id = uuid.uuid4().hex
            await sink.put(
                {
                    "v": 1,
                    "event_id": event_id,
                    "user_id": ident.user_id,
                    "agent_id": ident.agent_id,
                    "session_id": None,
                    "messages": [{"role": "user", "content": content}],
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return json.dumps({"accepted": True, "event_id": event_id}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return _safe_error("写入记忆", exc)

    @m.tool()
    async def recall(query: str, limit: int = 5) -> str:
        """按语义检索当前用户的长期记忆。

        Args:
            query: 自然语言问题或关键词。
            limit: 返回条数上限, 默认 5, 最大 20。
        """
        try:
            items = await core.retrieve(query, limit)
            return json.dumps({"results": items}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return _safe_error("检索记忆", exc)

    @m.tool()
    async def forget(memory_id: str) -> str:
        """删除当前用户的一条长期记忆。

        Args:
            memory_id: 记忆 ID, 可从 recall 的结果中获得。
        """
        try:
            if await core.delete_memory(memory_id):
                return f"已删除记忆 {memory_id}。"
            return f"未找到你的记忆 {memory_id}。"
        except Exception as exc:  # noqa: BLE001
            return _safe_error("删除记忆", exc)

    return m


def build_app(token=None, sink=None, authenticator=None):
    """只带 MCP 的独立服务 (不含 REST API), 鉴权方式与 REST 相同。"""
    from memory_service.api import build_app as build_memory_app
    from memory_service.events import make_sink

    return build_memory_app(token=token, sink=sink or make_sink(), mcp_enabled=True,
                            rest_enabled=False, authenticator=authenticator)


def main() -> None:
    """独立运行: python -m mcp_server.server (POST /mcp, GET /health)。"""
    import uvicorn

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    uvicorn.run(
        build_app(),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
    )


if __name__ == "__main__":
    main()
