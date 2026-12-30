# mem0-agent-memory-cn

**AWS 中国区的 Agent 记忆服务**,用 [Mem0](https://mem0.ai/) 实现,对标 [Amazon Bedrock AgentCore Memory](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory.html)。

中国区 (宁夏 / 北京) 的 AgentCore 只有 Runtime、Identity、Gateway 等组件,没有 Memory。本项目把 mem0 包成一个独立的记忆服务,部署在 ECS Fargate 上,给 AgentCore Runtime (或任何地方) 的 Agent 提供长期记忆,并按用户隔离。

- 境内模型可用: DeepSeek / 通义 / 智谱 / 自建 OpenAI 兼容模型; 也可跨境用 Bedrock (含 Bedrock 上的 DeepSeek)
- 企业级用户隔离: 用户身份取自 Keycloak / OIDC 的 JWT, 不信任请求体和模型给的参数
- 一键部署: CloudFormation + 一个脚本, 本机不需要 Docker
- 默认向量库 S3 Vectors (按用量计费, 无闲时成本), 可选 Aurora pgvector

**实测** (cn-northwest-1, 2026-12-30): Bedrock `deepseek.v3-v1:0` 抽取 + `cohere.embed-multilingual-v3` 向量化 + S3 Vectors。中文对话写入后约 5 秒可检索, 用户之间互相看不到、删不掉。全链路 Keycloak JWT → AgentCore Runtime 上的 Strands Agent → 记忆服务也已跑通: 新会话里 Agent 记得用户的忌口和排班, 另一个用户看不到。

## 和 AgentCore Memory 对照

| 能力 | AgentCore Memory | 本项目 |
|------|------------------|--------|
| 写入对话 | `CreateEvent` | `POST /v1/events` (异步, SQS FIFO) |
| 长期记忆抽取 | 内置策略 (事实/偏好/摘要) | mem0 用 LLM 抽取事实, 去重合并 |
| 检索 | `RetrieveMemoryRecords` (按 namespace) | `POST /v1/retrieve` (按用户 / agent) |
| 删除 | `DeleteMemoryRecord` | `DELETE /v1/memories/{id}` (只能删本人的) |
| 用户维度 | `actorId` (调用方传) | `user_id` (取自 JWT, 或受信请求头) |
| Agent 维度 | namespace | `X-Mem0-Agent-Id` |
| 鉴权 | IAM SigV4 | JWT (Keycloak) / 共享 token; IAM 模式规划中 |
| Strands 集成 | `AgentCoreMemorySessionManager` | `MemoryHook` (每轮自动检索 + 写入) |
| 短期记忆 (原始事件回放) | `ListEvents` | 由 Agent 侧 Strands SessionManager 存 S3; 服务端暂无 ListEvents |
| 工具调用 | — | 可选 MCP `/mcp` (`remember` / `recall` / `forget`) |

## 架构

```
Agent (Strands, AgentCore Runtime)
  └─ MemoryHook ── Bearer <用户 JWT> ──► ALB ──► Memory API (ECS Fargate)
        每轮前  POST /v1/retrieve ─────────────► mem0.search ──► S3 Vectors
        每轮后  POST /v1/events ──► SQS FIFO ──► Worker (ECS) ──► mem0.add ──► LLM 抽取 ──► S3 Vectors
        用户主动 MCP /mcp remember / recall / forget ──► 同一服务, 同一队列
                                     │
                      LLM / Embedding: DeepSeek, 通义 ... 或 Bedrock (跨境)
```

- 抽取慢 (调 LLM, 几秒) 所以走队列, 不阻塞对话; 检索快, 同步返回。
- 同一用户的事件按顺序处理 (`MessageGroupId=user_id`), `event_id` 去重; 失败重试 5 次后进死信队列, 并触发告警。
- 记忆服务出错时 Hook 只记日志, 对话照常进行。

## 目录结构

```
mem0-agent-memory-cn/
├── memory_service/            # 记忆服务 (服务端 + Agent 侧 SDK)
│   ├── api.py                 #   REST API /v1/*, 挂载 /mcp, 入口 python -m memory_service.api
│   ├── worker.py              #   SQS 消费者, 调 mem0.add, 入口 python -m memory_service.worker
│   ├── auth.py                #   鉴权: jwt (Keycloak/OIDC) | token
│   ├── core.py                #   请求身份、校验、记忆操作 (REST / MCP / worker 共用)
│   ├── events.py              #   事件队列: SQS FIFO 或进程内 (本地开发)
│   └── client.py              #   Agent 侧: MemoryServiceClient + Strands MemoryHook
├── mcp_server/server.py       # MCP 工具 remember / recall / forget (可独立运行)
├── memory/
│   ├── long_term.py           # mem0 的薄封装 LongTermMemory
│   ├── bedrock_converse.py    # 补丁: Bedrock 上的 DeepSeek / Qwen 等走 Converse API
│   ├── s3vectors_store.py     # 补丁: S3 Vectors 多条件过滤改写成 $and
│   └── session.py             # Agent 侧短期记忆 (Strands S3SessionManager)
├── config/                    # 环境变量 → 配置; 构造 mem0 配置 (LLM / Embedder / 向量库)
├── infrastructure/
│   ├── cloudformation/memory-service.yaml   # 记忆服务: ECR, CodeBuild, SQS, ECS, ALB, S3 Vectors
│   ├── cloudformation/memory-infra.yaml     # 原始 Demo 用: VPC + Aurora + EC2 (记忆服务不需要)
│   ├── deploy_memory_service.sh             # 一键部署脚本
│   └── destroy_memory_service.sh            # 一键清理脚本
├── Dockerfile.memory          # 服务镜像 (API 与 Worker 共用)
├── requirements-service.txt   # 服务镜像依赖 (不含 Strands)
├── requirements.txt           # 本地开发 / Agent 示例的全部依赖
├── scripts/smoke_test.py      # 部署后冒烟测试 (连真实服务)
├── tests/                     # 单元测试 (不连 AWS)
├── examples/agentcore_runtime/   # 示例: AgentCore Runtime 上的 Agent 接入记忆服务 (已实测)
├── agents/ app.py examples/*.py validate.py   # 原始 Demo: Agent 与 mem0 同进程
└── docs/
    ├── legacy-demo.md         # 原始 Demo 说明 (EC2 + Aurora)
    └── cost-comparison.md
```

## 快速开始: 部署到宁夏

**前置**
1. 操作机: AWS CLI v2 (已配置目标中国区账号, 权限能建 CloudFormation / IAM / VPC / ECS / ECR / CodeBuild / SQS / S3 / S3 Vectors / SSM)、`python3`、`curl`、`sha256sum`。不需要 Docker。
2. 模型 key 存进 SSM SecureString (只在你自己的终端里输入, 不要发给别人):

```bash
# 境内模型 (默认): DeepSeek + 通义
aws ssm put-parameter --region cn-northwest-1 --type SecureString --name mem0-agent-memory-deepseek-key  --value '<key>'
aws ssm put-parameter --region cn-northwest-1 --type SecureString --name mem0-agent-memory-dashscope-key --value '<key>'
# 或者 Bedrock (跨境; key 要能在 BedrockRegion 调用所选模型)
aws ssm put-parameter --region cn-northwest-1 --type SecureString --name mem0-agent-memory-bedrock-key   --value '<key>'
```

3. 用 `jwt` 鉴权时需要一个 OIDC IdP (中国区没有 Cognito 用户池, 可用独立项目 `keycloak-aws-cn` 部署 Keycloak)。没有 IdP 时先用 `AUTH_MODE=token`。

**部署** (在项目根目录执行; 默认自建 VPC, 栈名 `mem0-agent-memory`)

```bash
# A. 境内模型 + Keycloak JWT 鉴权 (推荐)
ALLOWED_CIDR=<你的出口IP>/32 \
OIDC_ISSUER=http://<keycloak>/realms/agents OIDC_AUDIENCE=memory-api \
bash infrastructure/deploy_memory_service.sh

# B. 境内模型 + 共享 token 鉴权 (没有 IdP 时)
ALLOWED_CIDR=<你的出口IP>/32 AUTH_MODE=token bash infrastructure/deploy_memory_service.sh

# C. Bedrock 上的 DeepSeek-V3.1 + Cohere 多语言向量 + 共享 token (已实测)
LLM_PROVIDER=bedrock EMBEDDER_PROVIDER=bedrock AUTH_MODE=token \
EXTRA_PARAMS="LLMModel=deepseek.v3-v1:0 EmbedderModel=cohere.embed-multilingual-v3 BedrockRegion=us-west-2" \
ALLOWED_CIDR=<你的出口IP>/32 bash infrastructure/deploy_memory_service.sh

# 复用已有 VPC (子网要能出公网: 公有子网, 或私有子网 + NAT 并加 EXTRA_PARAMS="AssignPublicIp=DISABLED")
VPC_ID=vpc-xxxx SUBNET_IDS=subnet-aaaa,subnet-bbbb ALLOWED_CIDR=... bash infrastructure/deploy_memory_service.sh
```

首次部署约 15 分钟 (主要是 CodeBuild 装依赖)。脚本流程: 检查鉴权配置和 SSM 参数 (token 模式下自动生成 `mem0-agent-memory-token`) → 首次建栈 (任务数 0) → 打包源码上传 S3 → CodeBuild 构建镜像推 ECR → 用新镜像启动 API 和 Worker → 等 `/health` 通过, 打印地址。源码不变时重跑会跳过构建。

**验证**

```bash
pip install boto3 httpx
python scripts/smoke_test.py --stack mem0-agent-memory --region cn-northwest-1
# jwt 模式: 先用两个不同用户取 access token, 放进 MEMORY_TEST_JWT_A / MEMORY_TEST_JWT_B 再运行
```

脚本会写入两段对话, 等 Worker 抽取, 再检查检索、用户隔离、删除和 MCP, 结束时清理测试数据。期望输出 `10/10 通过`。

| 变量 | 默认 | 说明 |
|------|------|------|
| `ALLOWED_CIDR` | 必填 | 允许访问 ALB 的网段 |
| `STACK` | `mem0-agent-memory` | 栈名, 也是所有资源名的前缀 |
| `VPC_ID` / `SUBNET_IDS` | 空 (自建 VPC) | 复用已有 VPC |
| `LLM_PROVIDER` / `EMBEDDER_PROVIDER` | `deepseek` / `qwen` | 也可 `zhipu` / `siliconflow` / `openai_compatible` / `bedrock`, 见"模型适配" |
| `LLM_KEY_PARAM` / `EMB_KEY_PARAM` / `BEDROCK_KEY_PARAM` | `mem0-agent-memory-*-key` | 存模型 key 的 SSM 参数名 |
| `VECTOR_STORE` | `s3_vectors` | `pgvector` 时还要 `PG_HOST` (以及可选 `PG_PORT` / `PG_DATABASE` / `DB_SG_ID`), 密码放 SSM `mem0-agent-memory-db-password` |
| `AUTH_MODE` | `jwt` | `token` 为共享密钥模式 |
| `OIDC_ISSUER` | jwt 必填 | 须与 token 的 `iss` 完全一致; ECS 任务要能访问 |
| `OIDC_AUDIENCE` / `OIDC_ALLOWED_CLIENTS` | 至少一个 | 期望的 `aud` / 允许的 `azp` |
| `OIDC_USER_CLAIM` | `sub` | 用户 ID 所在 claim |
| `CERTIFICATE_ARN` | 空 | 填了才开 HTTPS 443; 不填只有 HTTP 80, token 明文传输, 仅限测试 |
| `LB_SCHEME` | `internet-facing` | Agent 在同 VPC 时用 `internal` |
| `DESIRED_COUNT` / `WORKER_COUNT` | `1` / `1` | API / Worker 任务数 |
| `MCP_ENABLED` | `true` | 关掉后不提供 `/mcp` |
| `CREATE_NAT` | `false` | 自建 VPC 时额外建私有子网 + NAT + S3 网关终端节点 + Runtime 安全组, 给 VPC 模式的 AgentCore Runtime 用 (NAT 按小时计费) |
| `PIP_INDEX_URL` | 华为云 | CodeBuild 构建用的 pip 源 |
| `EXTRA_PARAMS` | 空 | 其他模板参数, 如 `LLMModel=... BedrockRegion=...` |

换模型 key 后要重启任务才会生效:

```bash
aws ecs update-service --region cn-northwest-1 --cluster mem0-agent-memory --service mem0-agent-memory-api    --force-new-deployment
aws ecs update-service --region cn-northwest-1 --cluster mem0-agent-memory --service mem0-agent-memory-worker --force-new-deployment
```

## 接口

所有接口都要 `Authorization: Bearer <...>`; 可选 `X-Mem0-Agent-Id` 区分不同 Agent。

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/v1/retrieve` | `{"query", "limit"?, "threshold"?}` → `{"results": [{id, memory, score, created_at}]}` |
| POST | `/v1/events` | `{"messages": [{role, content}], "session_id"?, "event_id"?}` → 202 `{"event_id"}` |
| GET | `/v1/memories?limit=` | 列出本人记忆 |
| DELETE | `/v1/memories/{id}` | 只能删本人的, 否则 404 |
| POST | `/mcp` | MCP (streamable HTTP, 无状态) 工具 `remember` / `recall` / `forget` |
| GET | `/health` | 免鉴权 |

## 身份与用户隔离

请求体和工具参数里的身份一律不信。`MEMORY_AUTH_MODE` 选模式:

| 模式 | Bearer 内容 | 用户 ID 来源 | 适用 |
|------|-------------|--------------|------|
| `jwt` (默认) | 终端用户的 Keycloak access token | token 的 `sub` (可改 `OIDC_USER_CLAIM`) | 生产 |
| `token` | 服务间共享密钥 (SSM `mem0-agent-memory-token`) | 请求头 `X-Mem0-User-Id` | 内网 / 测试 |
| `iam` (规划中) | 预签名的 `sts:GetCallerIdentity` | 请求头, 调用方角色在白名单内才信 | 对标 AgentCore Memory 的 IAM 模式 |

jwt 模式用 IdP 的 JWKS 验签 (从 `{issuer}/.well-known/openid-configuration` 自动发现, 缓存 10 分钟), 校验 `iss`、`exp`、`aud`、`azp`, 只接受非对称算法 (拒绝 `none` / HS256)。token 无效 401, client 不在白名单 403, IdP 不可达 503。

Keycloak 配置: 给 Agent 用的 client 加一个 Audience mapper, 把 `memory-api` 写进 access token 的 `aud`; 或者用 `OIDC_ALLOWED_CLIENTS` 限定 `azp`。中国区没有 Cognito 用户池, Keycloak 部署见独立项目 `keycloak-aws-cn`。

## Agent 接入

完整示例 (部署到 AgentCore Runtime、Keycloak 用户 token、端到端实测结果) 见 [examples/agentcore_runtime](examples/agentcore_runtime/README.md)。

```python
from strands import Agent
from memory_service.client import MemoryServiceClient, MemoryHook

client = MemoryServiceClient(
    base_url=API_URL,
    token_provider=lambda: current_user_access_token(),  # jwt 模式: 每次请求取当前用户 token
    agent_id="support-bot",
)
# token 模式: MemoryServiceClient(base_url=API_URL, token=SHARED_TOKEN, user_id=login_user_id)
agent = Agent(system_prompt="...", hooks=[MemoryHook(client, session_id=sid)])
agent("我下周要去银川出差")
```

`MemoryHook` 每轮开始前用用户输入检索记忆, 临时拼进 system prompt (标明是参考数据不是指令; 不写进对话历史, 避免被再次抽取成新记忆); 每轮结束后把本轮问答发给 `/v1/events`, 再恢复 system prompt。

Agent 跑在 AgentCore Runtime 上时: Runtime 用 VPC 模式, 记忆服务的 ALB 用 `internal`, 安全组只放行 Runtime。用户 JWT 的传递方式:
- 有备案域名 + HTTPS: Runtime 开 `customJWTAuthorizer` (指向 Keycloak), 并在请求头白名单放行 `Authorization`。
- 没有域名: Runtime 用 IAM 入站鉴权, 用户 JWT 放在自定义请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Custom-*` 里传给 Agent, Agent 再转给记忆服务。

## 模型适配

| Provider | 抽取 (LLM) | 向量化 | 说明 |
|----------|-----------|--------|------|
| 境内直连 | `deepseek-chat` / `qwen-plus` / `glm-4-plus` | 通义 `text-embedding-v3` (1024) / 智谱 `embedding-3` | 走 mem0 的 `openai` provider + `openai_base_url` |
| 硅基流动 | `deepseek-ai/DeepSeek-V3` 等 | `BAAI/bge-m3` (1024) | `siliconflow`, 默认地址 `https://api.siliconflow.cn/v1` |
| 自建 / IDC / 任意 OpenAI 兼容接口 | vLLM、SGLang、Xinference 等 | BGE-M3、TEI 等 | `openai_compatible`, 必须填 `LLMBaseUrl` / `EmbedderBaseUrl` |
| Bedrock (跨境) | `deepseek.v3-v1:0` / Claude | `cohere.embed-multilingual-v3` (中文好于 Titan) | Bedrock API key 以 `AWS_BEARER_TOKEN_BEDROCK` 注入, SQS / S3 Vectors 仍用中国区任务角色 |

**用自己的模型 Endpoint 和 key** (抽取和向量化可以各用各的):

```bash
# 1. key 放进 SSM (自建服务不需要 key 时也要建, 值随便填)
aws ssm put-parameter --region cn-northwest-1 --type SecureString --name my-llm-key --value '<key>'
aws ssm put-parameter --region cn-northwest-1 --type SecureString --name my-emb-key --value '<key>'

# 2. 部署时指定 provider、地址、模型、维度和 key 参数名
LLM_PROVIDER=openai_compatible EMBEDDER_PROVIDER=openai_compatible \
LLM_KEY_PARAM=my-llm-key EMB_KEY_PARAM=my-emb-key \
EXTRA_PARAMS="LLMModel=Qwen3-32B LLMBaseUrl=http://10.0.0.5:8000/v1 EmbedderModel=bge-m3 EmbedderBaseUrl=http://10.0.0.6:8080/v1 EmbedderDims=1024" \
ALLOWED_CIDR=... bash infrastructure/deploy_memory_service.sh

# 硅基流动示例
LLM_PROVIDER=siliconflow EMBEDDER_PROVIDER=siliconflow LLM_KEY_PARAM=sf-key EMB_KEY_PARAM=sf-key \
EXTRA_PARAMS="LLMModel=deepseek-ai/DeepSeek-V3 EmbedderModel=BAAI/bge-m3 EmbedderDims=1024" ...
```

| 注意 | 说明 |
|------|------|
| 网络 | ECS 任务要能访问这个地址。IDC 内网地址需要 VPC 通过 VPN / 专线 / TGW 打通, 一般用私有子网 + `VPC_ID` / `SUBNET_IDS` 复用已有 VPC |
| 接口要求 | `/v1/chat/completions` 支持 `response_format={"type":"json_object"}`; `/v1/embeddings` |
| `EmbedderDims` | 必须等于模型实际输出维度 (bge-m3 是 1024), 也决定向量索引维度 |
| `EmbedderSendDimensions` | 是否把维度作为 `dimensions` 参数传给接口。`auto` 时 `openai_compatible` / `siliconflow` 不传 (很多自建服务不认), 其他传 |
| HTTPS 证书 | 必须是可信证书; 自签名证书的内网服务暂不支持, 请用 HTTP 或可信证书 |
| 换模型 | 换 embedding 模型或维度时要换新的 `VectorIndexName` |

- mem0 抽取要求模型返回 JSON (`response_format=json_object`), DeepSeek / 通义 / 智谱都支持。
- mem0 2.2.1 对 Bedrock 上的 DeepSeek 等模型走旧的 InvokeModel, 返回解析不了; `memory/bedrock_converse.py` 让它们改走 Converse API。
- DeepSeek-V3.1 在 Bedrock 上不在 us-east-1, 用 `BedrockRegion=us-west-2`。
- **跨境调用会把记忆内容送到海外区处理, 上线前需过合规。**
- mem0 版本固定为 `2.2.1`: 两个补丁依赖它的内部实现, 升级前先跑测试。

## 向量库

| | S3 Vectors (默认) | Aurora pgvector |
|--|-------------------|-----------------|
| 闲时费用 | 几乎为 0 | 最少 0.5 ACU 持续计费 |
| 检索延迟 | 约 100 ms 级 | 毫秒级 |
| mem0 BM25 混合检索 | 不支持 (只做语义检索) | 支持 |
| 列出某用户全部记忆 | 扫描整个索引 | SQL 过滤 |

- 向量桶和索引由模板创建 (`DeletionPolicy: Retain`), 索引维度 = `EmbedderDims`。**换 embedding 模型或维度时要换新的 `VectorIndexName`。**
- mem0 2.2.1 的 S3 Vectors 多条件过滤会报 `Invalid filter`; `memory/s3vectors_store.py` 把它改写成 `$and`。
- `forget` / 删除按 ID 直接取出再核对归属, 不扫全索引。

## 测试

```bash
python -m pytest tests -q          # 单元测试, 不连 AWS
MEMORY_API_TOKEN=<随机串> python -m memory_service.api   # 本地运行, 不设 MEMORY_QUEUE_URL 时事件在进程内处理
```

## 中国区踩坑记录

| 问题 | 解决 |
|------|------|
| IAM 信任策略 `ecs-tasks.amazonaws.com.cn` 报 Invalid principal | ECS / CodeBuild 服务主体写 `ecs-tasks.amazonaws.com` / `codebuild.amazonaws.com` |
| CodeBuild 里清华、北外 pip 源 "from versions: none" | 用华为云 (默认) 或阿里云 |
| Docker Hub 不通 | 基础镜像用 `public.ecr.aws/docker/library/python:3.12-slim` |
| cfn-lint 报 `AWS::S3Vectors::*` 不存在 | 它的区域数据过时, 以 `aws cloudformation describe-type` 为准 |
| 中国区没有 Cognito 用户池 | 自建 Keycloak |
| 公网 443 需要 ICP 备案域名 | 没域名时先走内网 / HTTP 方案 |

## 已知限制

- 服务端没有短期记忆的原始事件回放 (对标 `ListEvents`)。
- 默认 HTTP; 生产需要 `CERTIFICATE_ARN` 开 HTTPS。
- mem0 的变更历史存在任务本地 SQLite (`MEM0_DIR`), 任务重启会丢失, 不影响记忆本身。
- pgvector 模式需要自备 Aurora / PostgreSQL (可用 `memory-infra.yaml` 建), 模板不负责建库。

## 清理

```bash
STACK=mem0-agent-memory bash infrastructure/destroy_memory_service.sh            # 删栈, 保留记忆数据
STACK=mem0-agent-memory DELETE_VECTORS=yes bash infrastructure/destroy_memory_service.sh   # 连 S3 Vectors 里的记忆一起删
```

脚本会先清空源码桶和 ECR 仓库 (否则删栈失败), 再删栈。S3 Vectors 向量桶和索引设了 `Retain`, 默认保留; `DELETE_VECTORS=yes` 才删除, **删除后记忆无法恢复**。SSM 里的 key 不会删除。原始 Demo 的清理见 [docs/legacy-demo.md](docs/legacy-demo.md)。
