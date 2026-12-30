"""示例 Agent: 部署在 AgentCore Runtime 上, 用 MemoryHook 接入 mem0-agent-memory 记忆服务。

调用链:
  调用方 ── InvokeAgentRuntime (IAM SigV4)
         ── 请求头 X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token: <用户 JWT>
  Agent (本文件) ── MemoryHook ── Bearer <用户 JWT> ──► 记忆服务 (jwt 模式, 按 sub 隔离用户)

用户 JWT 由 Runtime 的请求头白名单透传进来; Agent 不解析也不信任它, 只原样转给记忆服务,
由记忆服务验签并取出用户 ID。会话 ID 用 Runtime 的 runtimeSessionId。

环境变量 (由 deploy.sh 设置):
  MEMORY_API_URL      记忆服务地址, 如 http://<alb>
  MODEL_ID            Agent 主模型, 默认 deepseek.v3-v1:0
  BEDROCK_REGION      默认 us-west-2
  BEDROCK_KEY_PARAM   存 Bedrock API key 的 SSM 参数名 (跨境调用海外 Bedrock 时用)
  SSM_REGION          SSM 所在区域, 默认 cn-northwest-1
"""
from __future__ import annotations

import logging
import os

import boto3
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel

from memory_service.client import MemoryHook, MemoryServiceClient

log = logging.getLogger("demo-agent")
logging.basicConfig(level=logging.INFO)

USER_TOKEN_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token"
SYSTEM_PROMPT = (
    "你是一个贴心的中文助手。回答简洁。"
    "如果系统提示里有关于当前用户的长期记忆, 在相关时自然地用上。"
    "关于用户本人的事实 (姓名、忌口、排班、偏好等) 只能来自用户本轮的话或下面的长期记忆; "
    "没有依据时直接说你还不知道, 请用户告诉你, 绝不要编造。"
)

app = BedrockAgentCoreApp()


def _load_bedrock_key() -> None:
    """冷启动时从 SSM 取 Bedrock API key, botocore 读到这个变量就用 Bearer 认证。"""
    param = os.environ.get("BEDROCK_KEY_PARAM")
    if param and not os.environ.get("AWS_BEARER_TOKEN_BEDROCK"):
        ssm = boto3.client("ssm", region_name=os.environ.get("SSM_REGION", "cn-northwest-1"))
        os.environ["AWS_BEARER_TOKEN_BEDROCK"] = ssm.get_parameter(
            Name=param, WithDecryption=True)["Parameter"]["Value"]


_load_bedrock_key()
MODEL = BedrockModel(
    model_id=os.environ.get("MODEL_ID", "deepseek.v3-v1:0"),
    region_name=os.environ.get("BEDROCK_REGION", "us-west-2"),
    temperature=0.3,
)


def _header(context, name: str):
    headers = getattr(context, "request_headers", None) or {}
    want = name.lower()
    return next((v for k, v in headers.items() if k.lower() == want), None)


@app.entrypoint
def invoke(payload, context):
    prompt = (payload or {}).get("prompt", "").strip()
    if not prompt:
        return {"error": "payload 需要 prompt 字段"}
    user_token = _header(context, USER_TOKEN_HEADER)
    session_id = getattr(context, "session_id", None)

    hooks = []
    if user_token:
        client = MemoryServiceClient(
            base_url=os.environ["MEMORY_API_URL"],
            token=user_token,
            agent_id="demo-agent",
            timeout=10,
        )
        hooks.append(MemoryHook(client, session_id=session_id, top_k=5))
    else:
        log.warning("请求没有用户 token, 本轮不使用记忆")

    agent = Agent(model=MODEL, system_prompt=SYSTEM_PROMPT, hooks=hooks, callback_handler=None)
    result = agent(prompt)
    text = "".join(b.get("text", "") for b in result.message.get("content", []) if isinstance(b, dict))
    return {"answer": text, "memory": bool(user_token), "session_id": session_id}


if __name__ == "__main__":
    app.run()
