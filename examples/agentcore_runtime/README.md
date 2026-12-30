# 示例: AgentCore Runtime 上的 Agent 接入记忆服务

一个 Strands Agent, 部署在 AgentCore Runtime (直接部署代码, Python 3.12, arm64), 通过 `MemoryHook` 自动读写 mem0-agent-memory 记忆服务。用户身份来自 Keycloak JWT, 记忆服务按 JWT 的 `sub` 隔离用户。

```
调用方 (IAM SigV4) ── InvokeAgentRuntime
   └─ 请求头 X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token: <用户 JWT>
        └─ AgentCore Runtime (请求头白名单透传) ── agent.py
              ├─ 主模型: Bedrock DeepSeek-V3.1 (us-west-2, Bearer key 从 SSM 读)
              └─ MemoryHook ── Bearer <用户 JWT> ──► 记忆服务 (jwt 模式)
                    每轮前 /v1/retrieve, 每轮后 /v1/events
```

Agent 不解析也不信任用户 JWT, 只原样转给记忆服务, 由记忆服务验签。没有 token 时 Agent 照常回答, 但不读写记忆。

## 实测结果 (cn-northwest-1, 2026-12-30)

| 检查 | 结果 |
|------|------|
| alice 说"我叫张三...不吃香菜, 每周三下午值班" | 记忆服务抽出 3 条事实 |
| alice 开新会话问"推荐午饭, 注意忌口; 我哪天值班" | "推荐没有香菜的土豆烧鸡块, 您周三下午值班" |
| bob 开新会话问同样的问题 | "我目前还不知道您的值班安排和忌口信息" |
| 不带 token 调用 | "我还不知道您的值班安排" |

每轮调用约 4~5 秒。

## 部署

前置: 记忆服务已用 jwt 模式部署 (见主 README); Bedrock key 在 SSM `mem0-agent-memory-bedrock-key`; 本机有 aws CLI v2、python3, 以及 `uv` 或 `pip`。

```bash
bash examples/agentcore_runtime/deploy.sh
```

脚本会: 下载 arm64 依赖并打包 (约 31 MB) → 上传到 `<agent>-code-<账号>-<区域>` 桶 → 创建执行角色 (日志、读 SSM 里的 Bedrock key、读代码包) → 创建或更新 Runtime, 设置请求头白名单和环境变量 → 等到 `READY`。

| 变量 | 默认 | 说明 |
|------|------|------|
| `AGENT_NAME` | `mem0_demo_agent` | Runtime 名 |
| `MEMORY_STACK` / `MEMORY_API_URL` | `mem0-agent-memory` | 记忆服务地址从栈输出读, 或直接给 |
| `MODEL_ID` / `BEDROCK_REGION` | `deepseek.v3-v1:0` / `us-west-2` | Agent 主模型 |
| `NETWORK_MODE` | `PUBLIC` | `VPC` 时还要 `SUBNET_IDS`、`SECURITY_GROUP_IDS` |

## 网络: Runtime 怎么访问记忆服务

| 方式 | 做法 | 适用 |
|------|------|------|
| `PUBLIC` 模式 | 记忆服务 ALB 要对 Runtime 的出口开放; 出口 IP 不固定, 只能放开 `0.0.0.0/0`, 安全靠 JWT, 并应开 HTTPS | 测试 |
| `VPC` 模式 (推荐) | Runtime 放在私有子网 (有 NAT, 用来访问海外 Bedrock 和 S3), 记忆服务用 `LB_SCHEME=internal`, 安全组只放行 Runtime 的安全组 | 生产 |

本次实测用的是 `PUBLIC` 模式, 测试期间临时放开了记忆服务 ALB 的 80 端口, 测完已关闭。

## 调用

```bash
pip install boto3
USER_TOKEN=<用户 access token> python examples/agentcore_runtime/invoke.py \
  --arn <Runtime ARN> --prompt "我不吃香菜, 每周三下午值班"
USER_TOKEN=<同一用户的 token> python examples/agentcore_runtime/invoke.py \
  --arn <Runtime ARN> --prompt "推荐一道午饭, 注意我的忌口"     # 新会话, 也能记住
```

`invoke.py` 用调用方自己的 IAM 身份签名, 把用户 JWT 放进自定义请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token`。

## 以后有备案域名 + HTTPS 时

Runtime 改用 `customJWTAuthorizer` (discoveryUrl 指向 Keycloak), 请求头白名单放行 `Authorization`; Agent 改为读 `Authorization` 头里的 token 转给记忆服务。这样 Runtime 自己也会验签, 调用方不再需要 IAM 权限。

## 清理

```bash
aws bedrock-agentcore-control delete-agent-runtime --region cn-northwest-1 --agent-runtime-id <id>
aws s3 rb s3://mem0-demo-agent-code-<账号>-cn-northwest-1 --force --region cn-northwest-1
aws iam delete-role-policy --role-name mem0-demo-agent-runtime-role --policy-name runtime
aws iam delete-role --role-name mem0-demo-agent-runtime-role
```
