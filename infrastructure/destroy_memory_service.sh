#!/usr/bin/env bash
# 清理 deploy_memory_service.sh 建的资源。
#
# 用法:
#   STACK=mem0-agent-memory bash infrastructure/destroy_memory_service.sh
#   STACK=mem0-agent-memory DELETE_VECTORS=yes bash infrastructure/destroy_memory_service.sh
#
# - 先清空源码桶和 ECR 仓库 (非空时 CloudFormation 删不掉), 再删栈。
# - S3 Vectors 向量桶/索引是 Retain: 默认保留; DELETE_VECTORS=yes 时一起删除 (记忆无法恢复)。
# - SSM 参数 (模型 key、token) 不删除。
set -euo pipefail

REGION="${REGION:-cn-northwest-1}"
STACK="${STACK:-mem0-agent-memory}"
DELETE_VECTORS="${DELETE_VECTORS:-no}"
AWS=(aws --region "$REGION")
log() { printf '[destroy_memory] %s\n' "$*"; }

out() {
  "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text 2>/dev/null || true
}

if ! "${AWS[@]}" cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1; then
  log "栈 $STACK 不存在"; exit 0
fi

BUCKET=$(out SourceBucketName)
REPO=$(out RepositoryUri); REPO="${REPO##*/}"
VBUCKET=$(out VectorBucketName)

if [[ -n "$BUCKET" && "$BUCKET" != None ]]; then
  log "清空源码桶 $BUCKET"
  "${AWS[@]}" s3 rm "s3://$BUCKET" --recursive --only-show-errors
fi

if [[ -n "$REPO" && "$REPO" != None ]]; then
  log "清空 ECR 仓库 $REPO"
  ids=$("${AWS[@]}" ecr list-images --repository-name "$REPO" --query 'imageIds[*]' --output json)
  if [[ "$ids" != "[]" ]]; then
    "${AWS[@]}" ecr batch-delete-image --repository-name "$REPO" --image-ids "$ids" >/dev/null
  fi
fi

log "删除栈 $STACK"
"${AWS[@]}" cloudformation delete-stack --stack-name "$STACK"
"${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "$STACK"
log "栈已删除"

if [[ -n "$VBUCKET" && "$VBUCKET" != None ]]; then
  if [[ "$DELETE_VECTORS" == yes ]]; then
    log "删除 S3 Vectors 向量桶 $VBUCKET (含索引)"
    for idx in $("${AWS[@]}" s3vectors list-indexes --vector-bucket-name "$VBUCKET" --query 'indexes[].indexName' --output text); do
      "${AWS[@]}" s3vectors delete-index --vector-bucket-name "$VBUCKET" --index-name "$idx"
    done
    "${AWS[@]}" s3vectors delete-vector-bucket --vector-bucket-name "$VBUCKET"
  else
    log "保留 S3 Vectors 向量桶 $VBUCKET (记忆数据); 要删除请加 DELETE_VECTORS=yes"
  fi
fi
log "完成"
