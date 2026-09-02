# Mem0 自建 vs AgentCore Memory 成本对比

> **目标**：给团队一份可复算的成本对比模型，帮助决定用 **Mem0 自建**还是 **AWS Bedrock AgentCore Memory** 作为 Agent 记忆层。
>
> **报价基准**：AWS us-east-1，2026-08 官网价。主对话 LLM 成本两个方案都要付，本文档只对比"记忆层增量成本"。
>
> **中国区注意**：AgentCore Memory 目前**未在 AWS 中国区上线**（cn-north-1 / cn-northwest-1 都不可用），中国区项目只能选 Mem0 自建。

---

## 1. 两个方案的架构差异

### Mem0 自建
```
应用 → Mem0 SDK → { Aurora PG (pgvector) 存记忆
                    S3 (Session 持久化)
                    LLM (抽取事实, 由 Mem0 触发)
                    Embedder (向量化) }
```
**你付**：基础设施 + Mem0 内部调 LLM/Embedding 的 token 钱。

### AgentCore Memory
```
应用 → AgentCore API → 全托管 (存储 + 抽事实 + 检索)
```
**你付**：按 event / record / retrieval 次数付费，抽事实的 LLM 成本**内含**在 storage 单价里。

---

## 2. 单价表

### Mem0 自建（各成本项）

| 项 | 单价（us-east-1）| 备注 |
|---|---------------|-----|
| EC2 t3.small | $0.021/hour ≈ $15/月 | 若共部署到已有服务则 $0 |
| EC2 t3.medium | $0.042/hour ≈ $30/月 | |
| Aurora Serverless v2 | $0.12/ACU-hour | 0.5 ACU 保底=$43/月; 支持 0 ACU auto-pause (15.10+/16.4+) |
| Aurora 存储 | $0.10/GB/月 | 记忆数据几乎可忽略 |
| S3 存储 | $0.023/GB/月 | Session 30 天生命周期,量小 |
| S3 请求 | PUT $5/1M, GET $0.4/1M | Session 读写 |
| Bedrock Claude Haiku 4.5 (input) | $0.0008/1K tokens | Mem0 抽事实推荐用便宜模型 |
| Bedrock Claude Haiku 4.5 (output) | $0.004/1K tokens | |
| Bedrock Claude Sonnet 4.5 (input) | $0.003/1K tokens | 主对话质量优先时用 |
| Bedrock Claude Sonnet 4.5 (output) | $0.015/1K tokens | |
| Bedrock Titan Embed v2 | $0.00002/1K tokens ≈ $0.02/1M | 极便宜, 可忽略 |
| OpenAI text-embedding-3-small | $0.00002/1K tokens | 同 Titan |
| 通义千问 text-embedding-v3 (国内) | ¥0.0005/1K ≈ $0.00007/1K | 中国区备选 |

### AgentCore Memory

| 项 | 单价 |
|---|-----|
| Short-Term Memory | **$0.25 / 1,000 new events** |
| Long-Term Memory Storage（built-in 策略，含 AWS 抽事实 LLM） | **$0.75 / 1,000 records/月** |
| Long-Term Memory Storage（self-managed 策略，你自己抽事实） | **$0.25 / 1,000 records/月** |
| Long-Term Memory Retrieval | **$0.50 / 1,000 retrievals** |

来源：<https://aws.amazon.com/bedrock/agentcore/pricing/>

---

## 3. 场景假设（用于估算）

统一假设：

- 每人每天 **10 轮**对话（1 轮 = 1 次 user 输入 + 1 次 assistant 输出）
- 每人平均积累 **50 条**长期记忆
- **30%** 对话触发 `remember` 工具（写长期记忆）
- **50%** 对话触发 `recall` 工具（读长期记忆）
- 每次 remember/recall 的 embedding tokens ~200
- 每次 Mem0 内部 LLM 抽事实 ~1500 输入 tokens + 200 输出 tokens
- Aurora Serverless v2 均值：小规模 0.5 ACU，中规模 1 ACU，大规模 2 ACU

---

## 4. 三种规模的估算

### 场景 A：小规模（100 DAU，30K 对话轮/月，5K 记忆）

**Mem0 自建**（共部署到已有服务，无独立 EC2）：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Aurora Serverless v2 (0.5 ACU 保底) | 24×30h × 0.5 ACU × $0.12 | $43 |
| S3 (Session, ~1GB) | | $1 |
| Bedrock 抽事实 (Claude Haiku, 9K 次) | 9K × ($0.0012 + $0.0008) = 9K × $0.002 | $18 |
| Embedding (Titan v2) | 30K × 0.5 × 200 tokens = 3M tokens | $0.1 |
| **Mem0 合计** | | **~$62/月** |

**AgentCore Memory**：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Short-term events | 30K × 2 = 60K | $15 |
| Long-term storage | 5K records | $3.75 |
| Long-term retrieval | 30K × 0.5 = 15K | $7.5 |
| **AgentCore 合计** | | **~$26/月** |

**AgentCore 便宜 60%**（Mem0 卡在 Aurora 保底门槛）。

**Mem0 优化**：若可容忍冷启动，Aurora 用 `MinCapacity=0`（auto-pause），空闲时段免费：

假设仅 8 小时/天有流量，其余 16 小时 auto-paused：
- Aurora: 8h × 30d × 0.5 ACU × $0.12 = $14
- Mem0 合计 → **~$33/月**（接近 AgentCore）

---

### 场景 B：中等规模（1,000 DAU，300K 对话轮/月，50K 记忆）

**Mem0 自建**：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Aurora Serverless v2 (~1 ACU 均值) | 24×30h × 1 ACU × $0.12 | $86 |
| S3 | | $3 |
| Bedrock 抽事实 (Haiku, 90K 次) | 90K × $0.002 | $180 |
| Embedding (Titan v2) | ~33M tokens | $0.66 |
| **Mem0 合计** | | **~$270/月** |

**AgentCore**：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Short-term events | 600K | $150 |
| Long-term storage | 50K records | $37.5 |
| Long-term retrieval | 150K | $75 |
| **AgentCore 合计** | | **~$262/月** |

**基本打平**（差价 <5%）。

---

### 场景 C：大规模（10,000 DAU，3M 对话轮/月，1M 记忆）

**Mem0 自建**：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Aurora Serverless v2 (~2 ACU 均值) | 24×30h × 2 ACU × $0.12 | $172 |
| S3 | | $20 |
| Bedrock 抽事实 (Haiku, 900K 次) | 900K × $0.002 | $1,800 |
| Embedding (Titan v2) | ~330M tokens | $6.6 |
| **Mem0 合计** | | **~$2,000/月** |

**AgentCore**：

| 项 | 用量 | 成本 |
|---|-----|-----|
| Short-term events | 6M | $1,500 |
| Long-term storage | 1M records | $750 |
| Long-term retrieval | 1.5M | $750 |
| **AgentCore 合计** | | **~$3,000/月** |

**Mem0 便宜 33%**。AgentCore 按 event/record 完全线性涨，Mem0 有基础设施摊薄效应。

---

## 5. 成本曲线示意

```
每月成本 (USD)
  ┃
$3K┃                              /  ← AgentCore 纯线性
   ┃                            /
$2K┃                          /
   ┃                        /  ── Mem0 自建 (Aurora 缓慢 + LLM 抽取线性)
$1K┃                    __/
   ┃              ____/
$300┃         __/
   ┃   ___/
 $50┃──∙$43 (Aurora 0.5 ACU 保底门槛)
   ┃
  $0┃───────┬─────────┬─────────┬────────
      100 DAU   1K DAU   2K DAU   10K DAU
                    ↑
             Breakeven ~1500 DAU
```

**Breakeven 大约 1,500 DAU**（Aurora 保底门槛决定）。用 `MinCapacity=0` 可以把 breakeven 提前到 ~500 DAU。

---

## 6. 成本优化建议

### Mem0 自建的三个杠杆

**1. 事实抽取用便宜模型**（最大杠杆）

Mem0 每次 `add()` 都会调一次 LLM 抽事实。默认容易配成主对话同款模型（Claude Sonnet），可优化：

| 模型 | 抽 1000 次事实成本 | 相对 |
|-----|------------------|-----|
| Claude Sonnet 4.5 | ~$7.5 | 1x |
| **Claude Haiku 4.5** | ~$2 | **0.27x**（推荐）|
| Nova Lite | ~$1 | 0.13x |
| Nova Micro | ~$0.5 | 0.07x |

配置方法（在 `config/mem0_config.py`）：给 Mem0 的 LLM 单独配 Haiku，主对话 Agent 保持 Sonnet：

```python
# 只改 Mem0 config, 不影响 Strands Agent 的主 LLM
def build_mem0_llm_config():
    return {
        "provider": "aws_bedrock",
        "config": {
            "model": "us.anthropic.claude-haiku-4-5-*",  # 抽事实用 Haiku
            "aws_region": settings.bedrock_region,
        },
    }
```

**2. Aurora 用 `MinCapacity=0`**

对 POC / 内部工具 / 低频场景，空闲时段可省下 $30-40/月。代价：从 0 唤醒需 5-15 秒。

**3. Session 用 File 而不是 S3**

单机部署且不需要跨节点共享 session 时，`SESSION_BACKEND=file` 完全免费。仅适合单实例。

### AgentCore 的两个杠杆

**1. 用 self-managed 策略**：如果你能自己抽事实（比如在应用层加一层 LLM 调用抽），long-term storage 从 $0.75 → $0.25/1000 records，省 66%。但你要自己付抽事实的 LLM 钱。

**2. 缩短 short-term memory 保留窗口**：AgentCore 允许配置保留策略，减少 event 累积。

---

## 7. 非成本对比维度

| 维度 | Mem0 自建 | AgentCore Memory |
|-----|----------|-----------------|
| **AWS 中国区** | ✅ 可用 | ❌ 未上线 |
| **运维负担** | 需维护 EC2/Aurora，Mem0 版本升级（v2 是破坏性）| 全托管，0 运维 |
| **代码依赖锁定** | Python 生态（Mem0 SDK 快速迭代）| AWS SDK 稳定 |
| **数据主权** | 数据在自己 Aurora，可导出/迁移 | 在 AWS 托管，跨账户/区可能受限 |
| **定制能力** | 抽取 prompt / 存储结构 / 索引策略全可调 | AWS 固定实现 |
| **冷启动/延迟** | Aurora 0 ACU 唤醒 ~15 秒 | 无冷启动 |
| **规模上限** | 单 Aurora 集群上限，需分片时复杂 | AWS 自动扩展 |
| **调试可见性** | 直接 SQL 查看向量库，易调试 | 通过 AWS API 查询，黑盒 |
| **HIPAA/合规** | 你自己负责 | AWS 已合规 (HIPAA-eligible, 2026-02) |

---

## 8. 决策建议

| 场景 | 推荐 | 关键理由 |
|-----|------|---------|
| **DAU < 500 且愿意接受冷启动** | AgentCore (无 Aurora 门槛) 或 Mem0 + 0 ACU | 都很便宜 |
| **DAU < 500 需稳定延迟** | AgentCore | Mem0 的 Aurora 保底门槛不划算 |
| **DAU 500 - 2,000** | 两者都行 | 差价 <20%，看运维偏好 |
| **DAU > 2,000** | Mem0（共部署）| AgentCore 线性涨，Mem0 有摊薄效应 |
| **中国区项目** | **只能 Mem0** | AgentCore 未上线 cn-region |
| **需要数据主权 / 深度定制 / 特殊 embedding** | Mem0 | AgentCore 是黑盒 |
| **HIPAA / 强合规要求 + 不想做合规工作** | AgentCore | 已 HIPAA-eligible |
| **POC / 内部原型** | AgentCore | 无运维负担 |

---

## 9. 附录：如何在自己的场景复算

假设你的场景：`N` DAU，每人每天 `R` 轮对话，每人平均 `M` 条记忆。

**Mem0 自建 (共部署)**（月成本，美元）：

```
月成本 ≈ Aurora + S3 + LLM 抽事实
       ≈ (0.5~2 ACU × 24 × 30 × 0.12)          # Aurora
       + (对话量估算 GB × 0.023)                # S3, 可忽略
       + (N × R × 30 × 0.3 × $0.002)           # LLM 抽事实 (Haiku)
       + (N × R × 30 × 0.8 × 200 × $0.00002/1000) # Embedding, 通常 <$10

对 1000 DAU, 10 轮/天, Haiku:
= 86 + 3 + 180 + 1 = ~$270/月
```

**AgentCore Memory**（月成本）：

```
月成本 = Short-term events + Long-term storage + Long-term retrieval
      = (N × R × 30 × 2 × $0.25/1000)          # 每轮 2 events
      + (N × M × $0.75/1000)                   # 存储
      + (N × R × 30 × 0.5 × $0.50/1000)        # 检索

对 1000 DAU, 10 轮/天, 50 records/人:
= 150 + 37.5 + 75 = ~$262/月
```

把你的实际参数代入即可。

---

## 10. 参考

- Mem0 官方文档：<https://docs.mem0.ai>
- AgentCore Memory 定价：<https://aws.amazon.com/bedrock/agentcore/pricing/>
- AgentCore Memory 文档：<https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/memory.html>
- Bedrock 模型定价：<https://aws.amazon.com/bedrock/pricing/>
- Aurora Serverless v2 定价：<https://aws.amazon.com/rds/aurora/pricing/>

---

*Last updated: 2026-08 · 报价随时变动，用于决策前请到 AWS 官网复核*
