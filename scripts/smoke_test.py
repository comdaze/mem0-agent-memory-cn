"""部署后冒烟测试: 写入 -> Worker 异步抽取 -> 检索 -> 用户隔离 -> 删除 -> MCP。

用法 (在能访问 ALB 的机器上, 即 ALLOWED_CIDR 内):
    pip install boto3 httpx
    python scripts/smoke_test.py --stack mem0-agent-memory --region cn-northwest-1

鉴权 (按栈输出 AuthMode 自动选):
  token 模式:   自动从栈输出找到 SSM 参数并读取共享 token (不打印)。
  jwt 模式:     通过环境变量传两个不同用户的 access token:
                MEMORY_TEST_JWT_A / MEMORY_TEST_JWT_B
  iam 模式:     用本机当前 AWS 凭据签名; 本机角色要在 IAM_ALLOWED_PRINCIPALS 里。
  iam+jwt 模式: 以上两样都要。

测试数据用随机用户 ID, 结束后自动删除。全部通过时退出码为 0。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

import boto3
import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stack", default="mem0-agent-memory")
    ap.add_argument("--region", default="cn-northwest-1")
    ap.add_argument("--timeout", type=int, default=240, help="等待抽取完成的秒数")
    args = ap.parse_args()

    cfn = boto3.client("cloudformation", region_name=args.region)
    outs = {o["OutputKey"]: o["OutputValue"]
            for o in cfn.describe_stacks(StackName=args.stack)["Stacks"][0]["Outputs"]}
    base, mode = outs["ApiUrl"], outs.get("AuthMode", "token")
    run = uuid.uuid4().hex[:6]
    agent = "smoke-test"

    users = {"A": f"smoke-a-{run}", "B": f"smoke-b-{run}"}
    iam_proof = None
    if mode in ("iam", "iam+jwt"):
        # 用本机当前 AWS 凭据签名; 本机角色要在 IAM_ALLOWED_PRINCIPALS 里
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        from memory_service.iam_auth import IAM_HEADER, build_iam_proof

        iam_proof = {IAM_HEADER: build_iam_proof(outs["IamServerId"], args.region)}
    if mode in ("jwt", "iam+jwt"):
        toks = {"A": os.environ.get("MEMORY_TEST_JWT_A"), "B": os.environ.get("MEMORY_TEST_JWT_B")}
        if not all(toks.values()):
            print(f"{mode} 模式需要环境变量 MEMORY_TEST_JWT_A / MEMORY_TEST_JWT_B (两个不同用户的 access token)")
            return 2
    if mode == "token":
        shared = boto3.client("ssm", region_name=args.region).get_parameter(
            Name=outs["ApiTokenParameter"], WithDecryption=True)["Parameter"]["Value"]

    def H(who):
        h = {"X-Mem0-Agent-Id": agent}
        if mode == "token":
            h.update({"Authorization": f"Bearer {shared}", "X-Mem0-User-Id": users[who]})
        elif mode == "iam":
            h.update({**iam_proof, "X-Mem0-User-Id": users[who]})
        elif mode == "iam+jwt":
            h.update({**iam_proof, "Authorization": f"Bearer {toks[who]}"})
        else:  # jwt
            h["Authorization"] = f"Bearer {toks[who]}"
        return h

    c = httpx.Client(base_url=base, timeout=60)
    results = []

    def check(name, cond, detail=""):
        results.append(bool(cond))
        print(("PASS " if cond else "FAIL ") + name + (f"  {detail}" if detail and not cond else ""))

    print(f"API: {base}  鉴权: {mode}")
    check("health", c.get("/health").status_code == 200)
    check("无凭据 -> 401", c.post("/v1/retrieve", json={"query": "x"}).status_code == 401)

    r = c.post("/v1/events", headers=H("A"), json={"session_id": f"s-{run}", "messages": [
        {"role": "user", "content": "我叫张三, 是风电场的运维工程师。我不吃香菜, 每周三下午值班。"},
        {"role": "assistant", "content": "好的, 记住了。"}]})
    check("用户 A 写入事件 202", r.status_code == 202, r.text[:200])
    r = c.post("/v1/events", headers=H("B"), json={"messages": [
        {"role": "user", "content": "我是李四, 喜欢喝咖啡, 负责光伏电站。"}]})
    check("用户 B 写入事件 202", r.status_code == 202, r.text[:200])

    hits, t0 = [], time.time()
    while time.time() - t0 < args.timeout:
        r = c.post("/v1/retrieve", headers=H("A"), json={"query": "我不吃什么? 我什么时候值班?", "limit": 5})
        if r.status_code != 200:
            check("检索 200", False, f"{r.status_code} {r.text[:300]}")
            break
        hits = r.json()["results"]
        if hits:
            break
        time.sleep(10)
    check(f"用户 A 记忆已抽取 ({int(time.time() - t0)}s)", bool(hits))
    for h in hits:
        print(f"     - {h['memory']}  (score={h.get('score')})")

    r = c.post("/v1/retrieve", headers=H("B"), json={"query": "香菜 值班 运维", "limit": 10})
    b_hits = r.json().get("results", []) if r.status_code == 200 else []
    check("用户 B 看不到 A 的记忆",
          r.status_code == 200 and not any("香菜" in h["memory"] or "值班" in h["memory"] for h in b_hits),
          json.dumps(b_hits, ensure_ascii=False)[:300])

    if hits:
        mid = hits[0]["id"]
        check("用户 B 删不掉 A 的记忆", c.delete(f"/v1/memories/{mid}", headers=H("B")).status_code == 404)
        check("用户 A 删除自己的记忆", c.delete(f"/v1/memories/{mid}", headers=H("A")).status_code == 200)
        left = c.get("/v1/memories", headers=H("A")).json()["results"]
        check("删除后查不到", all(m["id"] != mid for m in left))

    if "McpUrl" in outs:
        mh = {**H("A"), "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        r = c.post("/mcp", headers=mh, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "recall", "arguments": {"query": "我是谁"}}})
        ok = r.status_code == 200 and "失败" not in r.text
        check("MCP recall", ok, r.text[:300])

    for who in ("A", "B"):
        r = c.get("/v1/memories", headers=H(who))
        for m in r.json().get("results", []) if r.status_code == 200 else []:
            c.delete(f"/v1/memories/{m['id']}", headers=H(who))

    passed = all(results)
    print(f"\n{sum(results)}/{len(results)} 通过" + ("" if passed else "  (失败时查日志: aws logs tail /ecs/<stack> --since 15m)"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
