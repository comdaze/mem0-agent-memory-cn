"""后台 worker: 从 SQS 拉对话事件, 交给 mem0 抽取事实写入 Aurora。

- 处理成功才删除消息; 失败时消息在可见性超时后重新投递,
  超过队列的 maxReceiveCount 后进入死信队列 (DLQ)。
- 格式错误的消息不会重试, 直接删除并记日志 (重试也不会成功)。
- 收到 SIGTERM (ECS 停任务) 后处理完手上这批再退出。

环境变量: MEMORY_QUEUE_URL (必填), WORKER_VISIBILITY_TIMEOUT (默认 180 秒)
"""
from __future__ import annotations

import json
import logging
import os
import signal
import threading
from typing import Any, Optional

from . import core

log = logging.getLogger("memory-service.worker")


def handle_message(body: str) -> str:
    """处理一条消息。返回 'ok' | 'drop' (删除不重试); 异常表示需要重试。"""
    try:
        event = json.loads(body)
    except json.JSONDecodeError:
        log.error("drop: invalid JSON")
        return "drop"
    if not isinstance(event, dict) or event.get("v") != 1:
        log.error("drop: unknown event version")
        return "drop"
    try:
        result = core.add_event_sync(event)
    except core.ValidationError as exc:
        log.error("drop event %s: %s", event.get("event_id"), exc)
        return "drop"
    n = len(result.get("results", [])) if isinstance(result, dict) else 0
    log.info("event %s user=%s -> %d memories", event.get("event_id"), event.get("user_id"), n)
    return "ok"


def run(queue_url: str, client: Optional[Any] = None, stop: Optional[threading.Event] = None,
        visibility_timeout: int = 180, max_batches: Optional[int] = None) -> None:
    if client is None:
        import boto3

        client = boto3.client("sqs")
    stop = stop or threading.Event()
    batches = 0
    while not stop.is_set():
        resp = client.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=20,
            VisibilityTimeout=visibility_timeout,
            MessageSystemAttributeNames=["MessageGroupId"],
        )
        # FIFO: 同一用户的消息按顺序到达; 一条失败后同组后续消息先不处理, 保住顺序
        failed_groups = set()
        for msg in resp.get("Messages", []):
            group = (msg.get("Attributes") or {}).get("MessageGroupId")
            if group and group in failed_groups:
                continue
            try:
                handle_message(msg["Body"])
            except Exception:  # noqa: BLE001
                log.exception("event failed, will retry")
                if group:
                    failed_groups.add(group)
                continue
            client.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
        batches += 1
        if max_batches is not None and batches >= max_batches:
            break


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    queue_url = os.environ.get("MEMORY_QUEUE_URL", "").strip()
    if not queue_url:
        raise SystemExit("MEMORY_QUEUE_URL 未设置")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    # 启动时先建好 mem0 客户端, 配置错误尽早暴露
    core.get_memory_sync()
    log.info("worker started: %s", queue_url)
    run(queue_url, stop=stop,
        visibility_timeout=int(os.environ.get("WORKER_VISIBILITY_TIMEOUT", "180")))
    log.info("worker stopped")


if __name__ == "__main__":
    main()
