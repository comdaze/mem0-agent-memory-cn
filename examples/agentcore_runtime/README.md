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

Agent 不解析也不信任用户 JWT, 只原样转给记忆服务, 由记忆服务验签。没有用户身份时 Agent 照常回答, 但不读写记忆。

## 三种鉴权模式

Agent 跟随记忆服务的 `AUTH_MODE` (deploy.sh 自动读栈输出), 代码不用改:

| 记忆服务模式 | 调用方要传 | Agent 发给记忆服务 |
|--------------|-----------|--------------------|
| `jwt` | 请求头 `...-Custom-User-Token: <用户 JWT>` | `Bearer <用户 JWT>` |
| `iam` | 请求头 `...-Custom-User-Id: <用户 ID>` (调用方须是可信后端) | 执行角色签名的 IAM 证明 + `X-Mem0-User-Id` |
| `iam+jwt` | 请求头 `...-Custom-User-Token: <用户 JWT>` | IAM 证明 + `Bearer <用户 JWT>` |

`iam` / `iam+jwt` 模式下, 记忆服务的 `IAM_ALLOWED_PRINCIPALS` 要包含 Agent 的执行角色 (deploy.sh 结束时会打印它的 ARN)。

## 实测结果 (cn-northwest-1, 2026-12-30, Runtime VPC 模式)

| 检查 | `jwt` | `iam` | `iam+jwt` |
|------|-------|-------|-----------|
| alice 自我介绍后, 记忆服务抽出事实 | 通过 | 通过 | 通过 |
| alice 新会话记得"不吃香菜、周三下午值班" | 通过 | 通过 | 通过 |
| bob 新会话看不到 alice 的记忆 | 通过 | 通过 | 通过 |
| 不带用户身份时不用记忆 | 通过 | 通过 | 通过 |
| 记忆服务冒烟测试 (scripts/smoke_test.py) | 10/10 | 10/10 | 10/10 |

示例对话: alice 新会话问"推荐午饭, 注意忌口, 我哪天值班", Agent 答"推荐没有香菜的番茄炒蛋, 你每周三下午在风电场值班"; bob 问同样的问题, Agent 答"我目前没有关于您值班安排和忌口的信息"。`iam+jwt` 模式下只带 JWT、不带 IAM 证明的请求返回 401。每轮调用约 5 秒。

## 部署

前置: 记忆服务已部署 (`jwt` / `iam` / `iam+jwt` 任一, 见主 README); Bedrock key 在 SSM `mem0-agent-memory-bedrock-key`; 本机有 aws CLI v2、python3, 以及 `uv` 或 `pip`。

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
| `VPC` 模式 (推荐) | Runtime 放在私有子网, 经 NAT 访问海外 Bedrock 和记忆服务 (ALB 只放行 NAT 的公网 IP), 经 S3 网关终端节点拉代码包 | 生产 |

两种模式都已实测 5/5 通过。`PUBLIC` 模式测试期间临时放开了记忆服务 ALB 的 80 端口, 测完已关闭; 推荐用 `VPC` 模式:

```bash
# 1. 记忆服务加 NAT (仅自建 VPC 时): 新建 2 个私有子网 + NAT + S3 网关终端节点 + Runtime 安全组,
#    并把 NAT 的公网 IP 加进记忆服务 ALB 的白名单
CREATE_NAT=true <其余参数同首次部署> bash infrastructure/deploy_memory_service.sh

# 2. 读出私有子网和安全组, 用 VPC 模式部署 Agent
OUT() { aws --region cn-northwest-1 cloudformation describe-stacks --stack-name mem0-agent-memory \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
NETWORK_MODE=VPC SUBNET_IDS=$(OUT PrivateSubnetIds) SECURITY_GROUP_IDS=$(OUT RuntimeSecurityGroupId) \
  bash examples/agentcore_runtime/deploy.sh
```

NAT 网关按小时计费, 外加流量费。

## 调用

```bash
pip install boto3
USER_TOKEN=<用户 access token> python examples/agentcore_runtime/invoke.py \
  --arn <Runtime ARN> --prompt "我不吃香菜, 每周三下午值班"
USER_TOKEN=<同一用户的 token> python examples/agentcore_runtime/invoke.py \
  --arn <Runtime ARN> --prompt "推荐一道午饭, 注意我的忌口"     # 新会话, 也能记住

# iam 模式: 不需要 JWT, 由调用方 (可信后端) 直接给用户 ID
python examples/agentcore_runtime/invoke.py --arn <Runtime ARN> --user-id alice --prompt "..."
```

`invoke.py` 用调用方自己的 IAM 身份签名, 把用户 JWT 放进自定义请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token` (或把用户 ID 放进 `...-Custom-User-Id`)。

## 以后有备案域名 + HTTPS 时

Runtime 改用 `customJWTAuthorizer` (discoveryUrl 指向 Keycloak), 请求头白名单放行 `Authorization`; Agent 改为读 `Authorization` 头里的 token 转给记忆服务。这样 Runtime 自己也会验签, 调用方不再需要 IAM 权限。

## 清理

```bash
aws bedrock-agentcore-control delete-agent-runtime --region cn-northwest-1 --agent-runtime-id <id>
aws s3 rb s3://mem0-demo-agent-code-<账号>-cn-northwest-1 --force --region cn-northwest-1
aws iam delete-role-policy --role-name mem0-demo-agent-runtime-role --policy-name runtime
aws iam delete-role --role-name mem0-demo-agent-runtime-role
```
