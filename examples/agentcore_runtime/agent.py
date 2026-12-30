"""示例 Agent: 部署在 AgentCore Runtime 上, 用 MemoryHook 接入 mem0-agent-memory 记忆服务。

调用链:
  调用方 ── InvokeAgentRuntime (IAM SigV4)
         ── 请求头 X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token: <用户 JWT>
  Agent (本文件) ── MemoryHook ── Bearer <用户 JWT> ──► 记忆服务 (jwt 模式, 按 sub 隔离用户)

用户 JWT 由 Runtime 的请求头白名单透传进来; Agent 不解析也不信任它, 只原样转给记忆服务,
由记忆服务验签并取出用户 ID。会话 ID 用 Runtime 的 runtimeSessionId。

记忆服务是 iam / iam+jwt 模式时, Agent 还会用 Runtime 执行角色签名证明自己的身份;
iam 模式下用户 ID 来自请求头 X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Id (由可信后端填写)。

环境变量 (由 deploy.sh 设置):
  MEMORY_API_URL      记忆服务地址, 如 http://<alb>
  MEMORY_AUTH_MODE    jwt (默认) | iam | iam+jwt, 与记忆服务一致
  MEMORY_IAM_SERVER_ID  iam 类模式下记忆服务的服务 ID (栈输出 IamServerId)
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
USER_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Id"
AUTH_MODE = os.environ.get("MEMORY_AUTH_MODE", "jwt")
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
    user_id = _header(context, USER_ID_HEADER)
    session_id = getattr(context, "session_id", None)

    client = _memory_client(user_token, user_id)
    hooks = [MemoryHook(client, session_id=session_id, top_k=5)] if client else []
    if not client:
        log.warning("请求缺少用户身份 (mode=%s), 本轮不使用记忆", AUTH_MODE)

    agent = Agent(model=MODEL, system_prompt=SYSTEM_PROMPT, hooks=hooks, callback_handler=None)
    result = agent(prompt)
    text = "".join(b.get("text", "") for b in result.message.get("content", []) if isinstance(b, dict))
    return {"answer": text, "memory": bool(client), "session_id": session_id, "auth_mode": AUTH_MODE}


def _memory_client(user_token, user_id):
    """按记忆服务的鉴权模式构造客户端; 缺少该模式需要的用户身份时返回 None (不用记忆)。

    jwt      用户 JWT 原样转发, 记忆服务验签后取 sub
    iam      用 Runtime 执行角色签名证明身份, 用户 ID 由调用方 (可信后端) 在请求头给
    iam+jwt  两样都带
    """
    common = dict(base_url=os.environ["MEMORY_API_URL"], agent_id="demo-agent", timeout=10)
    iam = dict(iam_server_id=os.environ.get("MEMORY_IAM_SERVER_ID"),
               aws_region=os.environ.get("SSM_REGION", "cn-northwest-1"))
    if AUTH_MODE == "jwt":
        return MemoryServiceClient(token=user_token, **common) if user_token else None
    if AUTH_MODE == "iam":
        return MemoryServiceClient(user_id=user_id, **iam, **common) if user_id else None
    if AUTH_MODE == "iam+jwt":
        return MemoryServiceClient(token=user_token, **iam, **common) if user_token else None
    raise ValueError(f"未知的 MEMORY_AUTH_MODE: {AUTH_MODE}")


if __name__ == "__main__":
    app.run()
