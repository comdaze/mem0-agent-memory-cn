"""记忆服务 REST API (主路径) + 可选 MCP 工具 (挂在 /mcp)。

接口 (鉴权见 memory_service/auth.py: jwt 模式带用户 access token; token 模式带共享 token + X-Mem0-User-Id):

  POST   /v1/retrieve          {"query", "limit"?, "threshold"?}  -> 200 {"results": [...]}
  POST   /v1/events            {"messages": [{role, content}], "session_id"?, "event_id"?}
                                -> 202 {"event_id"}  (异步抽取, 不阻塞对话)
  GET    /v1/memories?limit=   -> 200 {"results": [...]}
  DELETE /v1/memories/{id}     -> 200 / 404 (只能删自己的)
  POST   /mcp                  MCP streamable HTTP (MCP_ENABLED=false 可关闭)
  GET    /health               免鉴权

环境变量:
  MEMORY_AUTH_MODE   jwt | token, 以及 OIDC_* / MEMORY_API_TOKEN (见 auth.py)
  MEMORY_QUEUE_URL   SQS FIFO 队列 URL; 不设则进程内处理 (仅本地开发)
  MEMORY_USER_HEADER / MEMORY_AGENT_HEADER   身份头名, 默认 X-Mem0-User-Id / X-Mem0-Agent-Id
  MCP_ENABLED        默认 true
  HOST / PORT        默认 0.0.0.0 / 8000
LLM / Embedder / pgvector 配置见 config/settings.py。
"""
from __future__ import annotations

import contextlib
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import core
from .auth import AuthMiddleware, Authenticator, authenticator_from_env
from .events import EventSink, make_sink

log = logging.getLogger("memory-service")


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, core.ValidationError):
        return JSONResponse({"error": str(exc)}, status_code=400)
    if isinstance(exc, core.IdentityError):
        return JSONResponse({"error": "missing caller identity"}, status_code=401)
    log.exception("request failed")
    return JSONResponse({"error": "internal error"}, status_code=500)


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise core.ValidationError("请求体必须是 JSON")
    if not isinstance(body, dict):
        raise core.ValidationError("请求体必须是 JSON 对象")
    return body


def build_app(token: Optional[str] = None, sink: Optional[EventSink] = None,
              mcp_enabled: Optional[bool] = None, rest_enabled: bool = True,
              authenticator: Optional[Authenticator] = None):
    sink = sink or make_sink()
    if mcp_enabled is None:
        mcp_enabled = os.environ.get("MCP_ENABLED", "true").lower() != "false"

    async def retrieve(request: Request) -> JSONResponse:
        try:
            body = await _json_body(request)
            threshold = body.get("threshold", 0.0)
            if threshold is not None and not isinstance(threshold, (int, float)):
                raise core.ValidationError("threshold 必须是数字")
            items = await core.retrieve(body.get("query"), body.get("limit", 5), threshold)
            return JSONResponse({"results": items})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    async def add_event(request: Request) -> JSONResponse:
        try:
            ident = core.current_identity()
            body = await _json_body(request)
            messages = core.validate_messages(body.get("messages"))
            session_id = body.get("session_id")
            if session_id is not None and not core.valid_id(session_id):
                raise core.ValidationError("session_id 不合法")
            event_id = body.get("event_id") or uuid.uuid4().hex
            if not core.valid_id(event_id):
                raise core.ValidationError("event_id 不合法")
            await sink.put(
                {
                    "v": 1,
                    "event_id": event_id,
                    "user_id": ident.user_id,
                    "agent_id": ident.agent_id,
                    "session_id": session_id,
                    "messages": messages,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return JSONResponse({"event_id": event_id}, status_code=202)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    async def list_memories(request: Request) -> JSONResponse:
        try:
            items = await core.list_memories(request.query_params.get("limit", "100"))
            return JSONResponse({"results": items})
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    async def delete_memory(request: Request) -> JSONResponse:
        try:
            if await core.delete_memory(request.path_params["memory_id"]):
                return JSONResponse({"deleted": True})
            return JSONResponse({"error": "not found"}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    routes = []
    if rest_enabled:
        routes += [
            Route("/v1/retrieve", retrieve, methods=["POST"]),
            Route("/v1/events", add_event, methods=["POST"]),
            Route("/v1/memories", list_memories, methods=["GET"]),
            Route("/v1/memories/{memory_id}", delete_memory, methods=["DELETE"]),
        ]

    mcp_app = None
    if mcp_enabled:
        from mcp_server.server import create_mcp

        mcp_app = create_mcp(sink).streamable_http_app()  # 自带 /mcp 路由
        routes.append(Route("/mcp", mcp_app, methods=["GET", "POST", "DELETE"]))

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if mcp_app is not None:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        else:
            yield

    app = Starlette(routes=routes, lifespan=lifespan)
    return AuthMiddleware(app, authenticator or authenticator_from_env(token))


def main() -> None:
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
