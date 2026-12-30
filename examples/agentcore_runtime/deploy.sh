#!/usr/bin/env bash
# 把示例 Agent 部署到 AgentCore Runtime (直接部署代码, Python 3.12, arm64)。
#
# 前置: 已用 infrastructure/deploy_memory_service.sh 部署记忆服务 (jwt 模式);
#       本机有 aws CLI v2、python3, 以及 uv 或 pip (用来下载 arm64 依赖)。
#
# 用法 (在项目根目录):
#   bash examples/agentcore_runtime/deploy.sh
#
# 可选环境变量:
#   REGION              默认 cn-northwest-1
#   AGENT_NAME          Runtime 名, 默认 mem0_demo_agent (字母数字下划线)
#   MEMORY_STACK        记忆服务栈名, 默认 mem0-agent-memory (读它的 ApiUrl)
#   MEMORY_API_URL      不想读栈输出时直接给
#   MODEL_ID            默认 deepseek.v3-v1:0 (Bedrock 上的 DeepSeek-V3.1)
#   BEDROCK_REGION      默认 us-west-2
#   BEDROCK_KEY_PARAM   默认 mem0-agent-memory-bedrock-key
#   NETWORK_MODE        PUBLIC (默认) | VPC
#   SUBNET_IDS / SECURITY_GROUP_IDS   NETWORK_MODE=VPC 时必填 (逗号分隔); 子网需能出公网 (NAT)
#   PIP_INDEX_URL       默认华为云 pip 源
set -euo pipefail

REGION="${REGION:-cn-northwest-1}"
AGENT_NAME="${AGENT_NAME:-mem0_demo_agent}"
MEMORY_STACK="${MEMORY_STACK:-mem0-agent-memory}"
MODEL_ID="${MODEL_ID:-deepseek.v3-v1:0}"
BEDROCK_REGION="${BEDROCK_REGION:-us-west-2}"
BEDROCK_KEY_PARAM="${BEDROCK_KEY_PARAM:-mem0-agent-memory-bedrock-key}"
NETWORK_MODE="${NETWORK_MODE:-PUBLIC}"
PIP_INDEX_URL="${PIP_INDEX_URL:-https://repo.huaweicloud.com/repository/pypi/simple/}"
HEADER="X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Token"
USER_ID_HEADER="X-Amzn-Bedrock-AgentCore-Runtime-Custom-User-Id"

AWS=(aws --region "$REGION")
log() { printf '[deploy_agent] %s\n' "$*"; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
ACCOUNT=$("${AWS[@]}" sts get-caller-identity --query Account --output text)
PARTITION=$("${AWS[@]}" sts get-caller-identity --query Arn --output text | cut -d: -f2)
SLUG=$(echo "$AGENT_NAME" | tr '_' '-' | tr '[:upper:]' '[:lower:]')
BUCKET="${SLUG}-code-${ACCOUNT}-${REGION}"
ROLE="${SLUG}-runtime-role"

mem_out() {
  "${AWS[@]}" cloudformation describe-stacks --stack-name "$MEMORY_STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
MEMORY_API_URL="${MEMORY_API_URL:-$(mem_out ApiUrl)}"
# 和记忆服务的鉴权模式保持一致 (jwt / iam / iam+jwt)
MEMORY_AUTH_MODE="${MEMORY_AUTH_MODE:-$(mem_out AuthMode)}"
MEMORY_IAM_SERVER_ID="${MEMORY_IAM_SERVER_ID:-$(mem_out IamServerId)}"
log "记忆服务: $MEMORY_API_URL (鉴权 $MEMORY_AUTH_MODE)"

# ---------- 1. 打包代码 + arm64 依赖 ----------
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
PKG="$WORK/pkg"; mkdir -p "$PKG/memory_service"
log "下载 arm64 依赖 (Python 3.12)"
if command -v uv >/dev/null 2>&1; then
  uv pip install -q --target "$PKG" --python-platform aarch64-manylinux2014 --python-version 3.12 \
    --only-binary :all: --index-url "$PIP_INDEX_URL" -r "$HERE/requirements.txt"
else
  python3 -m pip install -q --target "$PKG" --platform manylinux2014_aarch64 --python-version 3.12 \
    --implementation cp --only-binary=:all: --index-url "$PIP_INDEX_URL" -r "$HERE/requirements.txt"
fi
cp "$HERE/agent.py" "$PKG/"
cp "$ROOT/memory_service/__init__.py" "$ROOT/memory_service/client.py" "$ROOT/memory_service/iam_auth.py" \
  "$PKG/memory_service/"
( cd "$PKG" && python3 - "$WORK/agent.zip" <<'PY'
import os, sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w", zipfile.ZIP_DEFLATED) as z:
    for base, dirs, files in os.walk("."):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            p = os.path.join(base, f)
            z.write(p, os.path.relpath(p, "."))
PY
)
log "代码包 $(du -h "$WORK/agent.zip" | cut -f1)"

# ---------- 2. S3 桶 ----------
if ! "${AWS[@]}" s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
  log "创建代码桶 $BUCKET"
  "${AWS[@]}" s3api create-bucket --bucket "$BUCKET" \
    --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
  "${AWS[@]}" s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi
KEY="$AGENT_NAME/agent-$(date +%Y%m%d%H%M%S).zip"
"${AWS[@]}" s3 cp "$WORK/agent.zip" "s3://$BUCKET/$KEY" --only-show-errors

# ---------- 3. 执行角色 ----------
if ! "${AWS[@]}" iam get-role --role-name "$ROLE" >/dev/null 2>&1; then
  log "创建执行角色 $ROLE"
  "${AWS[@]}" iam create-role --role-name "$ROLE" --assume-role-policy-document "{
    \"Version\":\"2012-10-17\",
    \"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"bedrock-agentcore.amazonaws.com\"},
      \"Action\":\"sts:AssumeRole\",\"Condition\":{\"StringEquals\":{\"aws:SourceAccount\":\"$ACCOUNT\"}}}]}" >/dev/null
  sleep 10
fi
"${AWS[@]}" iam put-role-policy --role-name "$ROLE" --policy-name runtime --policy-document "{
  \"Version\":\"2012-10-17\",
  \"Statement\":[
    {\"Effect\":\"Allow\",\"Action\":[\"logs:CreateLogGroup\",\"logs:CreateLogStream\",\"logs:PutLogEvents\",\"logs:DescribeLogStreams\",\"logs:DescribeLogGroups\"],
     \"Resource\":\"arn:$PARTITION:logs:$REGION:$ACCOUNT:log-group:/aws/bedrock-agentcore/runtimes/*\"},
    {\"Effect\":\"Allow\",\"Action\":[\"xray:PutTraceSegments\",\"xray:PutTelemetryRecords\",\"cloudwatch:PutMetricData\"],\"Resource\":\"*\"},
    {\"Effect\":\"Allow\",\"Action\":[\"s3:GetObject\"],\"Resource\":\"arn:$PARTITION:s3:::$BUCKET/*\"},
    {\"Effect\":\"Allow\",\"Action\":[\"ssm:GetParameter\"],\"Resource\":\"arn:$PARTITION:ssm:$REGION:$ACCOUNT:parameter/$BEDROCK_KEY_PARAM\"},
    {\"Effect\":\"Allow\",\"Action\":[\"bedrock-agentcore:GetWorkloadAccessToken\",\"bedrock-agentcore:GetWorkloadAccessTokenForJWT\",\"bedrock-agentcore:GetWorkloadAccessTokenForUserId\"],\"Resource\":\"*\"}
  ]}"
ROLE_ARN=$("${AWS[@]}" iam get-role --role-name "$ROLE" --query Role.Arn --output text)

# ---------- 4. 创建 / 更新 Runtime ----------
if [[ "$NETWORK_MODE" == VPC ]]; then
  : "${SUBNET_IDS:?NETWORK_MODE=VPC 需要 SUBNET_IDS}" "${SECURITY_GROUP_IDS:?NETWORK_MODE=VPC 需要 SECURITY_GROUP_IDS}"
  NET="{\"networkMode\":\"VPC\",\"networkModeConfig\":{\"subnets\":[\"${SUBNET_IDS//,/\",\"}\"],\"securityGroups\":[\"${SECURITY_GROUP_IDS//,/\",\"}\"]}}"
else
  NET='{"networkMode":"PUBLIC"}'
fi
ARTIFACT="{\"codeConfiguration\":{\"code\":{\"s3\":{\"bucket\":\"$BUCKET\",\"prefix\":\"$KEY\"}},\"runtime\":\"PYTHON_3_12\",\"entryPoint\":[\"agent.py\"]}}"
ENVV="{\"MEMORY_API_URL\":\"$MEMORY_API_URL\",\"MEMORY_AUTH_MODE\":\"$MEMORY_AUTH_MODE\",\"MEMORY_IAM_SERVER_ID\":\"$MEMORY_IAM_SERVER_ID\",\"MODEL_ID\":\"$MODEL_ID\",\"BEDROCK_REGION\":\"$BEDROCK_REGION\",\"BEDROCK_KEY_PARAM\":\"$BEDROCK_KEY_PARAM\",\"SSM_REGION\":\"$REGION\"}"
HDRS="{\"requestHeaderAllowlist\":[\"$HEADER\",\"$USER_ID_HEADER\"]}"

RID=$("${AWS[@]}" bedrock-agentcore-control list-agent-runtimes \
  --query "agentRuntimes[?agentRuntimeName=='$AGENT_NAME'].agentRuntimeId | [0]" --output text)
if [[ -z "$RID" || "$RID" == None ]]; then
  log "创建 Runtime $AGENT_NAME"
  RID=$("${AWS[@]}" bedrock-agentcore-control create-agent-runtime --agent-runtime-name "$AGENT_NAME" \
    --role-arn "$ROLE_ARN" --agent-runtime-artifact "$ARTIFACT" --network-configuration "$NET" \
    --request-header-configuration "$HDRS" --environment-variables "$ENVV" \
    --query agentRuntimeId --output text)
else
  log "更新 Runtime $AGENT_NAME ($RID)"
  "${AWS[@]}" bedrock-agentcore-control update-agent-runtime --agent-runtime-id "$RID" \
    --role-arn "$ROLE_ARN" --agent-runtime-artifact "$ARTIFACT" --network-configuration "$NET" \
    --request-header-configuration "$HDRS" --environment-variables "$ENVV" >/dev/null
fi

for _ in $(seq 1 60); do
  ST=$("${AWS[@]}" bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RID" --query status --output text)
  [[ "$ST" == READY ]] && break
  [[ "$ST" == *FAILED* ]] && { log "Runtime 状态 $ST"; "${AWS[@]}" bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RID" --query failureReason --output text; exit 1; }
  sleep 10
done
ARN=$("${AWS[@]}" bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RID" --query agentRuntimeArn --output text)
log "完成。状态 $ST"
log "Runtime ARN: $ARN"
log "执行角色: $ROLE_ARN  (记忆服务用 iam / iam+jwt 模式时, 把它加进 IAM_ALLOWED_PRINCIPALS)"
log "调用: python examples/agentcore_runtime/invoke.py --arn $ARN --prompt '...' (用户 JWT 放在环境变量 USER_TOKEN)"
