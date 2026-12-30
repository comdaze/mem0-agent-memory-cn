"""写入事件队列。

- 设置了 MEMORY_QUEUE_URL: 发到 SQS FIFO 队列, 同一用户的事件按顺序处理,
  event_id 作为去重 ID (5 分钟内重复提交只处理一次)。
- 没设置 (本地开发): 在本进程后台线程里直接处理。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, Optional, Protocol, Set

from . import core

log = logging.getLogger("memory-service")


class EventSink(Protocol):
    async def put(self, event: Dict[str, Any]) -> None: ...


class SqsSink:
    def __init__(self, queue_url: str, client: Optional[Any] = None) -> None:
        self.queue_url = queue_url
        if client is None:
            import boto3

            client = boto3.client("sqs")
        self.client = client
        self.fifo = queue_url.endswith(".fifo")

    async def put(self, event: Dict[str, Any]) -> None:
        kwargs: Dict[str, Any] = {
            "QueueUrl": self.queue_url,
            "MessageBody": json.dumps(event, ensure_ascii=False),
        }
        if self.fifo:
            kwargs["MessageGroupId"] = event["user_id"]
            kwargs["MessageDeduplicationId"] = event["event_id"]
        await asyncio.to_thread(self.client.send_message, **kwargs)


class InlineSink:
    """本地开发用: 不经队列, 后台线程直接调 mem0.add。"""

    def __init__(self) -> None:
        self._tasks: Set[asyncio.Task] = set()

    async def put(self, event: Dict[str, Any]) -> None:
        task = asyncio.create_task(self._run(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _run(event: Dict[str, Any]) -> None:
        try:
            await asyncio.to_thread(core.add_event_sync, event)
        except Exception:  # noqa: BLE001
            log.exception("inline event %s failed", event.get("event_id"))

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def make_sink() -> EventSink:
    url = os.environ.get("MEMORY_QUEUE_URL", "").strip()
    if url:
        return SqsSink(url)
    log.warning("MEMORY_QUEUE_URL 未设置, 事件在进程内处理 (仅限本地开发)")
    return InlineSink()
