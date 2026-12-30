# mem0-agent-memory-cn

**AWS 中国区的 Agent 记忆服务**,用 [Mem0](https://mem0.ai/) 实现,对标 [Amazon Bedrock AgentCore Memory](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory.html)。

中国区 (宁夏 / 北京) 的 AgentCore 只有 Runtime、Identity、Gateway 等组件,没有 Memory。本项目把 mem0 包成一个独立的记忆服务,部署在 ECS Fargate 上,给 AgentCore Runtime (或任何地方) 的 Agent 提供长期记忆,并按用户隔离。

- **模型自选**: DeepSeek / 通义 / 智谱 / 硅基流动 / 自建或 IDC 的 OpenAI 兼容接口, 自定义 Endpoint 和 key; 也可跨境用 Bedrock (含 Bedrock 上的 DeepSeek)
- **企业级用户隔离**: 三种生产鉴权模式可选 —— `iam` (同 AgentCore Memory)、`jwt` (Keycloak / OIDC, 用户身份取自 token)、`iam+jwt` (两者都验); 从不信任请求体和模型给的身份
- **自动读写**: Strands `MemoryHook` 每轮自动检索和写入; 另有 MCP 工具给"记住 / 忘掉"这类主动操作
- **一键部署 / 清理**: CloudFormation + 脚本, 默认自建 VPC, 本机不需要 Docker
- **低成本**: 默认向量库 S3 Vectors (按用量计费, 无闲时成本), 可选 Aurora pgvector

**实测** (cn-northwest-1, 2026-12-30): Bedrock `deepseek.v3-v1:0` 抽取 + `cohere.embed-multilingual-v3` 向量化 + S3 Vectors。中文对话写入后约 5 秒可检索, 用户之间互相看不到、删不掉。三种生产鉴权模式都跑通了全链路 "AgentCore Runtime (VPC 模式) 上的 Strands Agent → 记忆服务": 新会话里 Agent 记得用户的忌口和排班, 另一个用户看不到 (冒烟测试 10/10, 端到端 5/5)。

## 和 AgentCore Memory 对照

| 能力 | AgentCore Memory | 本项目 |
|------|------------------|--------|
| 写入对话 | `CreateEvent` | `POST /v1/events` (异步, SQS FIFO) |
| 长期记忆抽取 | 内置策略 (事实/偏好/摘要) | mem0 用 LLM 抽取事实, 去重合并 |
| 检索 | `RetrieveMemoryRecords` (按 namespace) | `POST /v1/retrieve` (按用户 / agent) |
| 删除 | `DeleteMemoryRecord` | `DELETE /v1/memories/{id}` (只能删本人的) |
| 用户维度 | `actorId` (调用方传) | `user_id` (取自 JWT, 或受信请求头) |
| Agent 维度 | namespace | `X-Mem0-Agent-Id` |
| 鉴权 | 只有 IAM SigV4 | `iam` (同 AgentCore Memory) / `jwt` (Keycloak) / `iam+jwt`, 部署时选 |
| Strands 集成 | `AgentCoreMemorySessionManager` | `MemoryHook` (每轮自动检索 + 写入) |
| 短期记忆 (原始事件回放) | `ListEvents` | 由 Agent 侧 Strands SessionManager 存 S3; 服务端暂无 ListEvents |
| 工具调用 | — | 可选 MCP `/mcp` (`remember` / `recall` / `forget`) |

## 架构

### 部署架构

一个 CloudFormation 栈 (`memory-service.yaml`) 建出下图中"记忆服务"框里的全部资源; Keycloak 是独立项目 `keycloak-aws-cn`, 可部署在同一个 VPC。

```mermaid
flowchart LR
    subgraph Client["调用方"]
        Agent["Agent<br/>AgentCore Runtime<br/>或任意应用"]
    end

    subgraph VPC["VPC (模板自建 10.98.0.0/16, 或复用已有 VPC)"]
        direction LR
        subgraph Public["公有子网 x2"]
            ALB["ALB<br/>HTTP 80 / HTTPS 443"]
            subgraph ECS["ECS Fargate"]
                API["API 服务<br/>REST /v1/* + MCP /mcp<br/>鉴权: iam / jwt / iam+jwt"]
                Worker["Worker 服务<br/>mem0.add 抽取事实"]
            end
            NAT["NAT 网关<br/>(可选 CREATE_NAT)"]
        end
        subgraph Private["私有子网 x2 (可选)"]
            RT["VPC 模式的<br/>AgentCore Runtime"]
        end
        S3EP["S3 网关终端节点<br/>(可选)"]
    end

    subgraph Managed["托管服务 (中国区)"]
        SQS[("SQS FIFO<br/>+ 死信队列")]
        S3V[("S3 Vectors<br/>向量桶 / 索引")]
        SSM[("SSM 参数<br/>模型 key / token")]
        CW["CloudWatch<br/>日志 / 告警"]
        Build["CodeBuild → ECR<br/>构建服务镜像"]
    end

    subgraph IdP["身份"]
        KC["Keycloak<br/>keycloak-aws-cn<br/>(jwt 类模式)"]
        STS["AWS STS<br/>(iam 类模式)"]
    end

    subgraph Models["模型"]
        LLM["LLM / Embedding<br/>DeepSeek · 通义 · 智谱 · 硅基流动<br/>自建 OpenAI 兼容接口<br/>或海外 Bedrock (跨境)"]
    end

    Agent -->|"用户 JWT / IAM 证明"| ALB
    RT -->|"经 NAT"| ALB
    ALB --> API
    API -->|"检索 mem0.search"| S3V
    API -->|"写入事件"| SQS
    SQS --> Worker
    Worker -->|"写入记忆"| S3V
    API -. "验签 JWKS" .-> KC
    API -. "核对 IAM 证明" .-> STS
    API --> LLM
    Worker --> LLM
    API -. secrets .-> SSM
    Worker -. secrets .-> SSM
    API -.-> CW
    Worker -.-> CW
    Build -. 镜像 .-> ECS
    RT --> NAT
    RT --> S3EP
```

| 组件 | 作用 |
|------|------|
| ALB | 唯一入口, 安全组只放行 `ALLOWED_CIDR` (和 NAT 的公网 IP) |
| API 服务 | 鉴权、检索 (同步)、把写入请求放进队列、MCP 工具 |
| SQS FIFO | 同一用户的事件按顺序处理, `event_id` 去重, 失败 5 次进死信队列并告警 |
| Worker 服务 | 调 LLM 抽取事实, 去重合并, 写入向量库 |
| S3 Vectors | 长期记忆向量库, 按用量计费 (可换成 Aurora pgvector) |
| SSM 参数 | 模型 key、共享 token, 由任务定义注入, 不进镜像 |
| CodeBuild / ECR | 部署时从源码构建镜像, 本机不需要 Docker |
| NAT / 私有子网 (可选) | 给 VPC 模式的 AgentCore Runtime 出公网 (海外 Bedrock、本服务) |

- 抽取慢 (调 LLM, 几秒) 所以走队列, 不阻塞对话; 检索快, 同步返回。
- 记忆服务出错时 Agent 侧的 Hook 只记日志, 对话照常进行。

## 示例场景: 风电场运维助手

**场景**: 某风电企业在宁夏区用 AgentCore Runtime 部署了一个运维助手 Agent, 员工通过企业 Keycloak 登录后使用。员工希望助手"记得我": 下次换个会话、换台设备, 也不用重复介绍自己; 同时员工之间的信息不能串。

下图是 `jwt` 模式的流程; `iam` / `iam+jwt` 模式下 Agent 还会用 Runtime 执行角色签名证明自己的身份, 其余相同。

```mermaid
sequenceDiagram
    autonumber
    actor Alice as 张三 (alice)
    participant KC as Keycloak
    participant RT as AgentCore Runtime<br/>示例 Agent
    participant MEM as 记忆服务 API
    participant Q as SQS + Worker
    participant V as S3 Vectors

    Alice->>KC: 登录
    KC-->>Alice: access token (sub = alice 的 ID)

    Note over Alice,V: 会话 1: 自我介绍
    Alice->>RT: "我叫张三, 不吃香菜, 每周三下午值班"<br/>(IAM 调用 + 自定义请求头带 token)
    RT->>MEM: POST /v1/retrieve (Bearer token)
    MEM->>MEM: 验签 JWT, user = sub
    MEM->>V: 按 alice 检索
    V-->>MEM: 无记录
    RT-->>Alice: "你好张三, 记住了"
    RT->>MEM: POST /v1/events (本轮问答)
    MEM->>Q: 入队 (MessageGroupId = alice)
    Q->>V: LLM 抽取 3 条事实后写入

    Note over Alice,V: 会话 2: 新会话, 不再介绍自己
    Alice->>RT: "推荐午饭, 注意忌口, 我哪天值班?"
    RT->>MEM: POST /v1/retrieve
    MEM->>V: 按 alice 检索
    V-->>MEM: 不吃香菜 / 周三下午值班 / 运维工程师
    RT->>RT: 记忆临时拼进 system prompt
    RT-->>Alice: "推荐没有香菜的鱼香肉丝, 您周三下午值班"
```

**实测结果** (cn-northwest-1, 2026-12-30, Runtime VPC 模式):

| 谁 | 问什么 | Agent 回答 |
|----|--------|-----------|
| 张三 (会话 1) | 我叫张三, 风电场运维工程师, 不吃香菜, 每周三下午值班 | 你好张三, 已记住你的信息 |
| 张三 (新会话) | 推荐一道午饭, 注意忌口; 我哪天值班 | 推荐没有香菜的鱼香肉丝, 您每周三下午值班 |
| 李四 bob (新会话) | 我哪天值班, 有什么忌口 | 我还不知道您的值班安排和忌口信息 |
| 未登录 (无 token) | 我哪天值班 | 我还不知道您的值班安排 |

几个关键点:
1. **用户身份不由模型决定**: `jwt` 类模式下 Agent 不解析 token, 原样转给记忆服务, 记忆服务验签后取 `sub`, 即使 Agent 代码或模型出错也读不到别人的记忆; `iam` 模式下用户 ID 由可信的调用方给出。
2. **自动读写, 不靠模型决定**: `MemoryHook` 每轮前检索、每轮后写入, 和 AgentCore Memory 的 Strands 集成方式一致。
3. **写入异步**: 抽取在 Worker 里做, 对话不等它; 约 5 秒后新会话即可检索到。
4. **不编造**: 示例 Agent 的系统提示要求"没有依据时说不知道", 否则模型可能给没有记忆的用户编出排班。

部署和调用步骤见 [examples/agentcore_runtime](examples/agentcore_runtime/README.md)。

## 目录结构

```
mem0-agent-memory-cn/
├── memory_service/            # 记忆服务 (服务端 + Agent 侧 SDK)
│   ├── api.py                 #   REST API /v1/*, 挂载 /mcp, 入口 python -m memory_service.api
│   ├── worker.py              #   SQS 消费者, 调 mem0.add, 入口 python -m memory_service.worker
│   ├── auth.py                #   鉴权: jwt | iam | iam+jwt | token
│   ├── iam_auth.py            #   iam 证明: 预签名 sts:GetCallerIdentity 的生成与校验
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
├── agents/ app.py examples/*.py validate.py   # 原始 Demo: Agent 与 mem0 同进程 (见 docs/legacy-demo.md)
└── docs/
    ├── legacy-demo.md         # 原始 Demo 说明 (EC2 + Aurora)
    └── cost-comparison.md     # 原始 Demo 的成本对比 (Aurora 方案)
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

3. 选鉴权模式 (见"身份与用户隔离"): `jwt` / `iam+jwt` 需要一个 OIDC IdP (中国区没有 Cognito 用户池, 可用独立项目 [keycloak-aws-cn](https://github.com/comdaze/keycloak-aws-cn) 部署 Keycloak); 没有 IdP 时用 `iam` (要先知道 Agent 的执行角色 ARN)。

**部署** (在项目根目录执行; 默认自建 VPC, 栈名 `mem0-agent-memory`)

```bash
# A. 境内模型 + Keycloak JWT 鉴权 (推荐)
ALLOWED_CIDR=<你的出口IP>/32 \
OIDC_ISSUER=http://<keycloak>/realms/agents OIDC_AUDIENCE=memory-api \
bash infrastructure/deploy_memory_service.sh

# B. 境内模型 + IAM 鉴权 (同 AgentCore Memory, 不需要 IdP)
ALLOWED_CIDR=<你的出口IP>/32 AUTH_MODE=iam \
IAM_ALLOWED_PRINCIPALS=arn:aws-cn:iam::<账号>:role/<Agent 执行角色> \
bash infrastructure/deploy_memory_service.sh

# C. 本次实测的组合: Bedrock 上的 DeepSeek-V3.1 + Cohere 多语言向量 (三种鉴权模式都测过)
LLM_PROVIDER=bedrock EMBEDDER_PROVIDER=bedrock \
EXTRA_PARAMS="LLMModel=deepseek.v3-v1:0 EmbedderModel=cohere.embed-multilingual-v3 BedrockRegion=us-west-2" \
ALLOWED_CIDR=<你的出口IP>/32 AUTH_MODE=... bash infrastructure/deploy_memory_service.sh

# 给 VPC 模式的 AgentCore Runtime 用: 加上 CREATE_NAT=true (见下方参数表)

# 复用已有 VPC (子网要能出公网: 公有子网, 或私有子网 + NAT 并加 EXTRA_PARAMS="AssignPublicIp=DISABLED")
VPC_ID=vpc-xxxx SUBNET_IDS=subnet-aaaa,subnet-bbbb ALLOWED_CIDR=... bash infrastructure/deploy_memory_service.sh
```

首次部署约 10~15 分钟 (主要是 CodeBuild 装依赖)。脚本流程: 检查鉴权配置和 SSM 参数 (token 模式下自动生成 `mem0-agent-memory-token`) → 首次建栈 (任务数 0) → 打包源码上传 S3 → CodeBuild 构建镜像推 ECR → 用新镜像启动 API 和 Worker → 等 `/health` 通过, 打印地址。源码不变时重跑会跳过构建。

**验证**

```bash
pip install boto3 httpx
python scripts/smoke_test.py --stack mem0-agent-memory --region cn-northwest-1
```

脚本按栈输出 `AuthMode` 自动选鉴权方式:

| 模式 | 需要什么 |
|------|----------|
| `token` | 无 (自动读 SSM 里的共享 token) |
| `iam` | 本机 AWS 角色在 `IAM_ALLOWED_PRINCIPALS` 里 |
| `jwt` | 两个不同用户的 access token, 放进 `MEMORY_TEST_JWT_A` / `MEMORY_TEST_JWT_B` |
| `iam+jwt` | 以上两样 |

脚本会写入两段对话, 等 Worker 抽取, 再检查检索、用户隔离、删除和 MCP, 结束时清理测试数据。期望输出 `10/10 通过`。

| 变量 | 默认 | 说明 |
|------|------|------|
| `ALLOWED_CIDR` | 必填 | 允许访问 ALB 的网段 |
| `STACK` | `mem0-agent-memory` | 栈名, 也是所有资源名的前缀 |
| `VPC_ID` / `SUBNET_IDS` | 空 (自建 VPC) | 复用已有 VPC |
| `LLM_PROVIDER` / `EMBEDDER_PROVIDER` | `deepseek` / `qwen` | 也可 `zhipu` / `siliconflow` / `openai_compatible` / `bedrock`, 见"模型适配" |
| `LLM_KEY_PARAM` / `EMB_KEY_PARAM` / `BEDROCK_KEY_PARAM` | `mem0-agent-memory-*-key` | 存模型 key 的 SSM 参数名 |
| `VECTOR_STORE` | `s3_vectors` | `pgvector` 时还要 `PG_HOST` (以及可选 `PG_PORT` / `PG_DATABASE` / `DB_SG_ID`), 密码放 SSM `mem0-agent-memory-db-password` |
| `AUTH_MODE` | `jwt` | `jwt` / `iam` / `iam+jwt` / `token`, 见"身份与用户隔离" |
| `IAM_ALLOWED_PRINCIPALS` | 空 | `iam` / `iam+jwt` 必填: 允许的角色 ARN, 逗号分隔, 支持 `*` |
| `IAM_SERVER_ID` | 栈名 | `iam` / `iam+jwt` 的服务 ID, 调用方签名要带上 |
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

鉴权头按模式带 (见"身份与用户隔离"): `jwt` 带 `Authorization: Bearer <用户 JWT>`; `iam` 带 `X-Mem0-Iam-Auth` + `X-Mem0-User-Id`; `iam+jwt` 两样都带; 可选 `X-Mem0-Agent-Id` 区分不同 Agent。客户端 `MemoryServiceClient` 会自动带好。

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/v1/retrieve` | `{"query", "limit"?, "threshold"?}` → `{"results": [{id, memory, score, created_at}]}` |
| POST | `/v1/events` | `{"messages": [{role, content}], "session_id"?, "event_id"?}` → 202 `{"event_id"}` |
| GET | `/v1/memories?limit=` | 列出本人记忆 |
| DELETE | `/v1/memories/{id}` | 只能删本人的, 否则 404 |
| POST | `/mcp` | MCP (streamable HTTP, 无状态) 工具 `remember` / `recall` / `forget` |
| GET | `/health` | 免鉴权 |

## 身份与用户隔离

请求体和工具参数里的身份一律不信。部署时用 `AUTH_MODE` 选模式, 三种生产模式 + 一种测试模式:

| 模式 | 验证谁 | 用户 ID 来源 | 要 IdP 吗 | 适用 |
|------|--------|--------------|-----------|------|
| `jwt` (默认) | 终端用户 (Keycloak JWT) | JWT 的 `sub` (可改 `OIDC_USER_CLAIM`) | 要 | 用户之间严格隔离 |
| `iam` | 调用方的 IAM 角色 | 请求头 `X-Mem0-User-Id` (由调用方给) | 不要 | 照搬 AgentCore Memory 的用法 |
| `iam+jwt` | IAM 角色 + 用户 JWT | JWT 的 `sub` | 要 | 最严格: 既限定哪个 Agent, 又限定哪个用户 |
| `token` | 共享密钥 (SSM `mem0-agent-memory-token`) | 请求头 `X-Mem0-User-Id` | 不要 | 本地开发 / 测试 |

**怎么选**: `iam` 模式和 AgentCore Memory 一样, 信任调用方给的用户 ID (相当于 `actorId`), 白名单里的角色可以读写任何用户的记忆; 要防止 Agent 代码出错或被利用时串用户, 用 `jwt` 或 `iam+jwt`。

**iam 类模式怎么工作** (`memory_service/iam_auth.py`, 和 Vault / Kubernetes 的 AWS IAM 认证同一做法, 不需要 API Gateway):

```
调用方 (如 Runtime 执行角色) ── 用自己的凭据预签名 sts:GetCallerIdentity, 签名含 X-Mem0-Server-Id
   └─ 请求头 X-Mem0-Iam-Auth ──► 记忆服务 ── 原样转发 ──► STS ── 返回调用方 ARN
                                    └─ ARN 归一化成角色 ARN, 在 IAM_ALLOWED_PRINCIPALS 里才放行 (结果缓存 60 秒)
```

- 调用方的凭据不离开调用方; 记忆服务本身不需要 IAM 权限。
- 只转发到 AWS 官方 STS 端点, 只接受 `GetCallerIdentity`; 签名必须包含本服务的 ID (栈输出 `IamServerId`), 给别的服务签的证明用不了。
- 客户端: `MemoryServiceClient(base_url, iam_server_id=..., user_id=...)` (iam) 或再加 `token=用户JWT` (iam+jwt), 默认用当前进程的 AWS 凭据签名。

```bash
# iam 模式部署 (允许示例 Agent 的执行角色; 支持 * 通配)
AUTH_MODE=iam IAM_ALLOWED_PRINCIPALS=arn:aws-cn:iam::<账号>:role/mem0-demo-agent-runtime-role \
  ALLOWED_CIDR=... bash infrastructure/deploy_memory_service.sh
# iam+jwt: 再加上 OIDC_ISSUER / OIDC_AUDIENCE 等 jwt 参数
```

jwt 模式用 IdP 的 JWKS 验签 (从 `{issuer}/.well-known/openid-configuration` 自动发现, 缓存 10 分钟), 校验 `iss`、`exp`、`aud`、`azp`, 只接受非对称算法 (拒绝 `none` / HS256)。token 无效 401, client 不在白名单 403, IdP 不可达 503。

Keycloak 配置: 给 Agent 用的 client 加一个 Audience mapper, 把 `memory-api` 写进 access token 的 `aud`; 或者用 `OIDC_ALLOWED_CLIENTS` 限定 `azp`。中国区没有 Cognito 用户池, Keycloak 部署见独立项目 `keycloak-aws-cn`。

## Agent 接入

完整示例 (部署到 AgentCore Runtime、Keycloak 用户 token、端到端实测结果) 见 [examples/agentcore_runtime](examples/agentcore_runtime/README.md)。

```python
from strands import Agent
from memory_service.client import MemoryServiceClient, MemoryHook

# jwt 模式: 每次请求取当前用户的 access token
client = MemoryServiceClient(base_url=API_URL, agent_id="support-bot",
                             token_provider=lambda: current_user_access_token())
# iam 模式: 用当前进程的 AWS 凭据 (如 Runtime 执行角色) 签名, 用户 ID 由你的后端给
# client = MemoryServiceClient(base_url=API_URL, iam_server_id="mem0-agent-memory", user_id=uid)
# iam+jwt 模式: 两样都给
# client = MemoryServiceClient(base_url=API_URL, iam_server_id="mem0-agent-memory", token=user_jwt)
agent = Agent(system_prompt="...", hooks=[MemoryHook(client, session_id=sid)])
agent("我下周要去银川出差")
```

`MemoryHook` 每轮开始前用用户输入检索记忆, 临时拼进 system prompt (标明是参考数据不是指令; 不写进对话历史, 避免被再次抽取成新记忆); 每轮结束后把本轮问答发给 `/v1/events`, 再恢复 system prompt。

Agent 跑在 AgentCore Runtime 上时 (已实测):
- **网络**: Runtime 用 VPC 模式, 放在 `CREATE_NAT=true` 建的私有子网, 经 NAT 访问记忆服务 (ALB 只放行 NAT 的公网 IP) 和海外 Bedrock。复用已有 VPC 时, 也可以让记忆服务用 `LB_SCHEME=internal`, 安全组放行 Runtime。
- **用户身份**: 没有备案域名时, Runtime 用 IAM 入站鉴权, 用户 JWT (或 iam 模式下的用户 ID) 放在自定义请求头 `X-Amzn-Bedrock-AgentCore-Runtime-Custom-*` 里透传给 Agent。有备案域名 + HTTPS 后, Runtime 可改用 `customJWTAuthorizer` (指向 Keycloak) 并放行 `Authorization` 头 (未实测)。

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

- **实测范围**: 只在 AWS 上实测了 Bedrock (DeepSeek-V3.1 + Cohere)。境内直连、硅基流动、自建接口的配置构造有单元测试, 但还没用真实 key 跑过, 上线前请先跑 `scripts/smoke_test.py`。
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

| 测试 | 命令 | 说明 |
|------|------|------|
| 单元测试 | `python -m pytest tests -q` | 不连 AWS, 89 个; 覆盖鉴权 (含伪造 JWT / IAM 证明)、用户隔离、队列、Hook、模型配置 |
| 冒烟测试 | `python scripts/smoke_test.py` | 连部署好的服务, 10 项检查 |
| 端到端 | 见 [examples/agentcore_runtime](examples/agentcore_runtime/README.md) | AgentCore Runtime 上的 Agent 调用记忆服务 |

```bash
MEMORY_API_TOKEN=<随机串> python -m memory_service.api   # 本地运行 (token 模式), 不设 MEMORY_QUEUE_URL 时事件在进程内处理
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
| mem0 2.2.1 调 Bedrock 上的 DeepSeek 返回解析不了 | `memory/bedrock_converse.py` 改走 Converse API |
| mem0 2.2.1 的 S3 Vectors 多条件过滤报 `Invalid filter` | `memory/s3vectors_store.py` 改写成 `$and` |
| AgentCore Runtime 的 PUBLIC 模式出口 IP 不固定 | 用 VPC 模式 + NAT, ALB 只放行 NAT 的 IP |

## 已知限制

- 服务端没有短期记忆的原始事件回放 (对标 `ListEvents`)。
- 默认 HTTP; 生产需要 `CERTIFICATE_ARN` 开 HTTPS。HTTP 下 JWT 和 IAM 证明 (约 15 分钟有效) 都是明文, 只适合测试。
- `iam` 模式下白名单里的角色可以代表任何用户读写记忆 (和 AgentCore Memory 一样); 需要严格隔离时用 `jwt` / `iam+jwt`。
- ALB 名字固定为 `<栈名>-alb`, 已部署的栈不能直接改 `LB_SCHEME` (要换栈名重新部署)。
- 清理时默认保留 S3 Vectors 向量桶; 之后用同一个栈名重新部署会因向量桶已存在而失败, 要么清理时加 `DELETE_VECTORS=yes`, 要么换栈名。
- mem0 的变更历史存在任务本地 SQLite (`MEM0_DIR`), 任务重启会丢失, 不影响记忆本身。
- pgvector 模式需要自备 Aurora / PostgreSQL (可用 `memory-infra.yaml` 建), 模板不负责建库。

## 费用

| 资源 | 计费方式 | 备注 |
|------|----------|------|
| ECS Fargate (API + Worker) | 按 vCPU / 内存小时 | 默认各 1 个任务 (0.5 vCPU / 1 GB) |
| ALB | 按小时 + LCU | |
| NAT 网关 (可选) | 按小时 + 流量 | 只有 `CREATE_NAT=true` 才有 |
| S3 Vectors | 按存储和查询 | 记忆量小时几乎为 0 |
| SQS / CloudWatch / SSM | 按用量 | 很少 |
| 模型调用 | 按 token, 看所选供应商 | 每轮对话: 1 次向量化 (检索) + 1 次抽取 + 若干次向量化 (写入) |

## 清理

```bash
STACK=mem0-agent-memory bash infrastructure/destroy_memory_service.sh            # 删栈, 保留记忆数据
STACK=mem0-agent-memory DELETE_VECTORS=yes bash infrastructure/destroy_memory_service.sh   # 连 S3 Vectors 里的记忆一起删
```

脚本会先清空源码桶和 ECR 仓库 (否则删栈失败), 再删栈。S3 Vectors 向量桶和索引设了 `Retain`, 默认保留; `DELETE_VECTORS=yes` 才删除, **删除后记忆无法恢复**。SSM 里的 key 不会删除。示例 Agent 的清理见 [examples/agentcore_runtime](examples/agentcore_runtime/README.md#清理), 原始 Demo 的清理见 [docs/legacy-demo.md](docs/legacy-demo.md)。
