"""调用部署在 AgentCore Runtime 上的示例 Agent。

调用方用自己的 IAM 身份 (SigV4) 调 InvokeAgentRuntime, 用户 JWT 放在自定义请求头里透传给 Agent:
    USER_TOKEN=<用户 access token> python examples/agentcore_runtime/invoke.py \
        --arn <runtime arn> --session <会话ID, >=33 字符> --prompt "我不吃香菜"

不传 USER_TOKEN 时 Agent 不使用记忆。
"""
from __future__ import annotations

import argparse
import json
import os
import uuid

import boto3

HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token"
USER_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Id"


def invoke(arn: str, prompt: str, session: str, user_token: str | None, region: str,
           user_id: str | None = None) -> dict:
    """user_token: jwt / iam+jwt 模式用; user_id: iam 模式用 (调用方须是可信后端)。"""
    client = boto3.client("bedrock-agentcore", region_name=region)

    def add_header(request, **_):
        if user_token:
            request.headers.add_header(HEADER, user_token)
        if user_id:
            request.headers.add_header(USER_ID_HEADER, user_id)

    client.meta.events.register_first("before-sign.bedrock-agentcore.InvokeAgentRuntime", add_header)
    resp = client.invoke_agent_runtime(
        agentRuntimeArn=arn,
        runtimeSessionId=session,
        payload=json.dumps({"prompt": prompt}).encode(),
        contentType="application/json",
        accept="application/json",
    )
    body = resp["response"].read().decode()
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {"raw": body}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arn", required=True)
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--session", default=None, help="会话 ID, 至少 33 个字符; 默认随机")
    ap.add_argument("--region", default="cn-northwest-1")
    ap.add_argument("--user-id", default=None, help="iam 模式: 用户 ID (由可信后端给出)")
    a = ap.parse_args()
    session = a.session or f"session-{uuid.uuid4().hex}"
    out = invoke(a.arn, a.prompt, session, os.environ.get("USER_TOKEN"), a.region, a.user_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
