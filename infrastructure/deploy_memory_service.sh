#!/usr/bin/env bash
# 一键部署 Mem0 记忆服务 (API + Worker + SQS) 到 ECS Fargate。
#
# 前置:
#   1. AWS CLI v2 已配置好目标账号 (中国区), 本机有 python3 / curl
#   2. SSM 里已有 SecureString 模型 key (pgvector 模式还要数据库密码)
#      - 默认境内模型: DeepSeek key (LLM_KEY_PARAM) + 通义 DashScope key (EMB_KEY_PARAM)
#      - provider=bedrock: 海外区 Bedrock API key (BEDROCK_KEY_PARAM, 跨境调用)
#   3. jwt / iam+jwt 模式: Keycloak realm 的 issuer, 且 ECS 任务能访问它
#      iam / iam+jwt 模式: 调用方 (Agent 执行角色) 的 ARN, 填进 IAM_ALLOWED_PRINCIPALS
#
# 用法:
#   ALLOWED_CIDR=1.2.3.4/32 \
#   OIDC_ISSUER=https://sso.example.com/realms/acme OIDC_AUDIENCE=memory-api \
#   bash infrastructure/deploy_memory_service.sh
#
# 可选环境变量:
#   REGION            默认 cn-northwest-1
#   STACK             默认 mem0-agent-memory
#   VPC_ID / SUBNET_IDS  复用已有 VPC (子网逗号分隔); 都不填则模板自建 VPC
#   PG_HOST / PG_PORT / PG_DATABASE / DB_SG_ID   VECTOR_STORE=pgvector 时用
#   CREATE_NAT        true 时 (仅自建 VPC) 额外建私有子网 + NAT, 给 VPC 模式的 AgentCore Runtime; 默认 false
#   CERTIFICATE_ARN   ACM 证书, 填了才开 HTTPS
#   LB_SCHEME         internet-facing (默认) | internal
#   DESIRED_COUNT     API 任务数, 默认 1
#   WORKER_COUNT      Worker 任务数, 默认 1
#   MCP_ENABLED       默认 true (/mcp 提供 remember / recall / forget)
#   LLM_PROVIDER      默认 deepseek (也可 qwen / zhipu / siliconflow / openai_compatible / bedrock)
#   EMBEDDER_PROVIDER 默认 qwen (也可 zhipu / siliconflow / openai_compatible / bedrock)
#   AUTH_MODE         默认 jwt (也可 iam / iam+jwt / token)
#   IAM_ALLOWED_PRINCIPALS  iam / iam+jwt 必填: 允许的角色 ARN, 逗号分隔, 支持 * 通配
#   IAM_SERVER_ID     iam 模式的服务 ID, 默认栈名
#   OIDC_ISSUER / OIDC_AUDIENCE / OIDC_ALLOWED_CLIENTS / OIDC_USER_CLAIM / OIDC_JWKS_URL
#   VECTOR_STORE      默认 s3_vectors (也可 pgvector, 需 PG_HOST)
#   EXTRA_PARAMS      追加给 cloudformation deploy 的 Key=Value 参数 (空格分隔)
set -euo pipefail

REGION="${REGION:-cn-northwest-1}"
STACK="${STACK:-mem0-agent-memory}"
VPC_ID="${VPC_ID:-}"
SUBNET_IDS="${SUBNET_IDS:-}"
PG_HOST="${PG_HOST:-}"
PG_PORT="${PG_PORT:-5432}"
PG_DATABASE="${PG_DATABASE:-mem0}"
DB_SG_ID="${DB_SG_ID:-}"
CREATE_NAT="${CREATE_NAT:-false}"
DESIRED_COUNT="${DESIRED_COUNT:-1}"
WORKER_COUNT="${WORKER_COUNT:-1}"
MCP_ENABLED="${MCP_ENABLED:-true}"
LB_SCHEME="${LB_SCHEME:-internet-facing}"
CERTIFICATE_ARN="${CERTIFICATE_ARN:-}"
TOKEN_PARAM="${TOKEN_PARAM:-mem0-agent-memory-token}"
DB_PWD_PARAM="${DB_PWD_PARAM:-mem0-agent-memory-db-password}"
LLM_KEY_PARAM="${LLM_KEY_PARAM:-mem0-agent-memory-deepseek-key}"
EMB_KEY_PARAM="${EMB_KEY_PARAM:-mem0-agent-memory-dashscope-key}"
BEDROCK_KEY_PARAM="${BEDROCK_KEY_PARAM:-mem0-agent-memory-bedrock-key}"
LLM_PROVIDER="${LLM_PROVIDER:-deepseek}"
EMBEDDER_PROVIDER="${EMBEDDER_PROVIDER:-qwen}"
AUTH_MODE="${AUTH_MODE:-jwt}"
IAM_ALLOWED_PRINCIPALS="${IAM_ALLOWED_PRINCIPALS:-}"
IAM_SERVER_ID="${IAM_SERVER_ID:-}"
VECTOR_STORE="${VECTOR_STORE:-s3_vectors}"
# CodeBuild 构建镜像时用的 pip 源 (清华源在 CodeBuild 里不可用)
PIP_INDEX_URL="${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple/}"
OIDC_ISSUER="${OIDC_ISSUER:-}"
OIDC_AUDIENCE="${OIDC_AUDIENCE:-}"
OIDC_ALLOWED_CLIENTS="${OIDC_ALLOWED_CLIENTS:-}"
OIDC_USER_CLAIM="${OIDC_USER_CLAIM:-sub}"
OIDC_JWKS_URL="${OIDC_JWKS_URL:-}"
: "${ALLOWED_CIDR:?请设置 ALLOWED_CIDR, 例如 ALLOWED_CIDR=1.2.3.4/32}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$ROOT/infrastructure/cloudformation/memory-service.yaml"
AWS=(aws --region "$REGION")
log() { printf '[deploy_memory] %s\n' "$*"; }

# ---------- 1. 检查鉴权配置与密钥参数 ----------
if [[ "$AUTH_MODE" == iam || "$AUTH_MODE" == "iam+jwt" ]]; then
  [[ -n "$IAM_ALLOWED_PRINCIPALS" ]] || { log "$AUTH_MODE 模式需要 IAM_ALLOWED_PRINCIPALS"; exit 1; }
fi
if [[ "$AUTH_MODE" == jwt || "$AUTH_MODE" == "iam+jwt" ]]; then
  [[ -n "$OIDC_ISSUER" ]] || { log "jwt 模式需要 OIDC_ISSUER"; exit 1; }
  [[ -n "$OIDC_AUDIENCE$OIDC_ALLOWED_CLIENTS" ]] || { log "jwt 模式需要 OIDC_AUDIENCE 或 OIDC_ALLOWED_CLIENTS"; exit 1; }
  if ! curl -fsS -m 5 "${OIDC_ISSUER%/}/.well-known/openid-configuration" >/dev/null 2>&1; then
    log "提示: 本机访问不到 $OIDC_ISSUER, 请确认 ECS 任务所在网络能访问它"
  fi
fi
required=()
[[ "$VECTOR_STORE" == pgvector ]] && required+=("$DB_PWD_PARAM")
[[ "$LLM_PROVIDER" == bedrock ]] && required+=("$BEDROCK_KEY_PARAM") || required+=("$LLM_KEY_PARAM")
[[ "$EMBEDDER_PROVIDER" == bedrock ]] && required+=("$BEDROCK_KEY_PARAM") || required+=("$EMB_KEY_PARAM")
missing=()
for p in $(printf '%s\n' "${required[@]}" | sort -u); do
  if ! "${AWS[@]}" ssm get-parameter --name "$p" --query Parameter.Name --output text >/dev/null 2>&1; then
    missing+=("$p")
  fi
done
if ((${#missing[@]})); then
  log "缺少 SSM 参数: ${missing[*]}"
  log "请先用 aws ssm put-parameter --type SecureString 写入, 再重跑。"
  exit 1
fi
if [[ "$AUTH_MODE" == token ]] && ! "${AWS[@]}" ssm get-parameter --name "$TOKEN_PARAM" --query Parameter.Name --output text >/dev/null 2>&1; then
  log "生成 API token -> SSM $TOKEN_PARAM"
  "${AWS[@]}" ssm put-parameter --name "$TOKEN_PARAM" --type SecureString \
    --value "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" >/dev/null
fi

# ---------- 2. 网络 ----------
if [[ -n "$VPC_ID" && -z "$SUBNET_IDS" ]]; then
  SUBNET_IDS=$("${AWS[@]}" ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" \
    --query 'Subnets[].SubnetId' --output text | tr '\t' ',')
fi
if [[ -n "$VPC_ID" ]]; then log "复用 VPC $VPC_ID, 子网: $SUBNET_IDS"; else log "自建 VPC"; fi
if [[ "$VECTOR_STORE" == pgvector && -z "$PG_HOST" ]]; then
  log "VECTOR_STORE=pgvector 需要 PG_HOST"; exit 1
fi

deploy() {  # $1=DesiredCount $2=ImageTag
  # shellcheck disable=SC2086
  "${AWS[@]}" cloudformation deploy \
    --stack-name "$STACK" \
    --template-file "$TEMPLATE" \
    --capabilities CAPABILITY_IAM \
    --no-fail-on-empty-changeset \
    --parameter-overrides \
      VpcId="$VPC_ID" \
      SubnetIds="$SUBNET_IDS" \
      PgHost="$PG_HOST" \
      PgPort="$PG_PORT" \
      PgDatabase="$PG_DATABASE" \
      DBSecurityGroupId="$DB_SG_ID" \
      CreateNatGateway="$CREATE_NAT" \
      AllowedCidr="$ALLOWED_CIDR" \
      LoadBalancerScheme="$LB_SCHEME" \
      CertificateArn="$CERTIFICATE_ARN" \
      ApiTokenParameter="$TOKEN_PARAM" \
      DBPasswordParameter="$DB_PWD_PARAM" \
      LLMKeyParameter="$LLM_KEY_PARAM" \
      EmbedderKeyParameter="$EMB_KEY_PARAM" \
      BedrockKeyParameter="$BEDROCK_KEY_PARAM" \
      LLMProvider="$LLM_PROVIDER" \
      EmbedderProvider="$EMBEDDER_PROVIDER" \
      DesiredCount="$1" \
      WorkerDesiredCount="$WORKER_COUNT" \
      McpEnabled="$MCP_ENABLED" \
      AuthMode="$AUTH_MODE" \
      IamAllowedPrincipals="$IAM_ALLOWED_PRINCIPALS" \
      IamServerId="$IAM_SERVER_ID" \
      VectorStore="$VECTOR_STORE" \
      PipIndexUrl="$PIP_INDEX_URL" \
      OidcIssuer="$OIDC_ISSUER" \
      OidcAudience="$OIDC_AUDIENCE" \
      OidcAllowedClients="$OIDC_ALLOWED_CLIENTS" \
      OidcUserClaim="$OIDC_USER_CLAIM" \
      OidcJwksUrl="$OIDC_JWKS_URL" \
      ImageTag="$2" \
      ${EXTRA_PARAMS:-}
}
out() {
  "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

# ---------- 3. 首次建栈 (不起任务) ----------
if ! "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  log "首次创建栈 $STACK (DesiredCount=0)"
  deploy 0 latest
fi

# ---------- 4. 打包源码 + CodeBuild 构建镜像 ----------
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
( cd "$ROOT" && python3 - "$WORK/source.zip" <<'PY'
import sys, zipfile, pathlib
files = ["Dockerfile.memory", "requirements-service.txt"]
for d in ("config", "memory", "memory_service", "mcp_server"):
    files += [str(p) for p in pathlib.Path(d).rglob("*.py")]
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    for f in sorted(files):
        info = zipfile.ZipInfo(f, date_time=(2020, 1, 1, 0, 0, 0))
        info.external_attr = 0o644 << 16
        z.writestr(info, pathlib.Path(f).read_bytes())
PY
)
TAG="src-$(sha256sum "$WORK/source.zip" | cut -c1-12)"
REPO_NAME="$STACK"
if "${AWS[@]}" ecr describe-images --repository-name "$REPO_NAME" --image-ids imageTag="$TAG" >/dev/null 2>&1; then
  log "镜像 $TAG 已存在, 跳过构建"
else
  BUCKET=$(out SourceBucketName)
  PROJECT=$(out BuildProjectName)
  "${AWS[@]}" s3 cp "$WORK/source.zip" "s3://$BUCKET/source.zip" --only-show-errors
  BUILD_ID=$("${AWS[@]}" codebuild start-build --project-name "$PROJECT" \
    --environment-variables-override "name=IMAGE_TAG,value=$TAG,type=PLAINTEXT" \
      "name=PIP_INDEX_URL,value=$PIP_INDEX_URL,type=PLAINTEXT" \
    --query build.id --output text)
  log "CodeBuild 构建 $TAG: $BUILD_ID"
  while :; do
    STATUS=$("${AWS[@]}" codebuild batch-get-builds --ids "$BUILD_ID" \
      --query 'builds[0].buildStatus' --output text)
    [[ "$STATUS" != IN_PROGRESS ]] && break
    sleep 15
  done
  if [[ "$STATUS" != SUCCEEDED ]]; then
    log "构建失败: $STATUS。日志: aws logs tail /aws/codebuild/$PROJECT --region $REGION"
    exit 1
  fi
fi

# ---------- 5. 用新镜像起服务 ----------
log "更新服务: ImageTag=$TAG api=$DESIRED_COUNT worker=$WORKER_COUNT"
deploy "$DESIRED_COUNT" "$TAG"

HEALTH=$(out HealthUrl)
API_URL=$(out ApiUrl)
MCP_URL=$(out McpUrl)
log "等待健康检查: $HEALTH"
for _ in $(seq 1 40); do
  if curl -fsS -m 5 -k "$HEALTH" >/dev/null 2>&1; then
    log "完成。REST API: $API_URL/v1/  MCP: $MCP_URL"
    if [[ "$AUTH_MODE" == iam || "$AUTH_MODE" == "iam+jwt" ]]; then
      log "鉴权: $AUTH_MODE, 服务 ID $(out IamServerId), 允许的角色: $IAM_ALLOWED_PRINCIPALS"
    elif [[ "$AUTH_MODE" == jwt ]]; then
      log "鉴权: 带 Keycloak access token (iss=$OIDC_ISSUER), 用户取自 claim $OIDC_USER_CLAIM"
    else
      log "鉴权: 共享 token 在 SSM 参数 $TOKEN_PARAM; 请求头需带 X-Mem0-User-Id"
    fi
    log "队列: $(out EventQueueUrl)  死信: $(out DeadLetterQueueUrl)"
    exit 0
  fi
  sleep 15
done
log "服务已部署, 但从本机访问不到 $HEALTH (检查 ALLOWED_CIDR 是否包含本机出口 IP)"
