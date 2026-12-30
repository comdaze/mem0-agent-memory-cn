"""IAM 身份证明: 对标 AgentCore Memory 的 SigV4 鉴权, 但不需要 API Gateway。

做法与 Vault / Kubernetes 的 AWS IAM 认证相同:

  调用方 (如 AgentCore Runtime 的执行角色) 用自己的凭据**预签名**一个
  ``sts:GetCallerIdentity`` 请求, 放进请求头 ``X-Mem0-Iam-Auth`` 发给记忆服务;
  记忆服务把这个已签名请求原样转发给 STS, STS 返回调用方的 ARN;
  ARN 对应的角色在白名单里才放行。

调用方的凭据从不离开调用方, 记忆服务也不需要任何 IAM 权限。
签名里必须包含 ``X-Mem0-Server-Id`` 头 (值 = 本服务的 ID), 防止拿给别的服务的证明来冒用。

请求头 X-Mem0-Iam-Auth = base64url(JSON {"url", "headers", "body"})
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlparse

IAM_HEADER = "X-Mem0-Iam-Auth"
SERVER_ID_HEADER = "X-Mem0-Server-Id"
_STS_BODY = "Action=GetCallerIdentity&Version=2011-06-15"
# 只允许转发到 AWS 官方 STS 端点, 防止被当成任意 URL 的转发器 (SSRF)
_STS_HOST = re.compile(r"^sts(\.[a-z0-9-]+)?\.amazonaws\.com(\.cn)?$")
_ASSUMED_ROLE = re.compile(r"^arn:(aws[a-z-]*):sts::(\d{12}):assumed-role/([^/]+)/(.+)$")


class IamAuthError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Caller:
    arn: str            # STS 返回的原始 ARN
    principal: str      # 归一化后用于白名单比对: 角色 -> arn:<p>:iam::<acct>:role/<name>
    account: str


# --------------------------------------------------------------------------- #
# 调用方: 生成证明
# --------------------------------------------------------------------------- #
def build_iam_proof(server_id: str, region: str, session: Any = None) -> str:
    """用当前 AWS 凭据预签名 sts:GetCallerIdentity, 返回请求头 X-Mem0-Iam-Auth 的值。"""
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    session = session or boto3.session.Session()
    creds = session.get_credentials()
    if creds is None:
        raise RuntimeError("没有可用的 AWS 凭据")
    host = f"sts.{region}.amazonaws.com" + (".cn" if region.startswith("cn-") else "")
    url = f"https://{host}/"
    req = AWSRequest(method="POST", url=url, data=_STS_BODY, headers={
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        "Host": host,
        SERVER_ID_HEADER: server_id,
    })
    SigV4Auth(creds.get_frozen_credentials(), "sts", region).add_auth(req)
    doc = {"url": url, "headers": dict(req.headers.items()), "body": _STS_BODY}
    return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode()


# --------------------------------------------------------------------------- #
# 服务端: 校验证明
# --------------------------------------------------------------------------- #
def normalize_principal(arn: str) -> str:
    m = _ASSUMED_ROLE.match(arn)
    if m:
        partition, account, role, _session = m.groups()
        return f"arn:{partition}:iam::{account}:role/{role}"
    return arn


class IamVerifier:
    def __init__(self, server_id: str, allowed: Sequence[str], http: Any = None,
                 cache_seconds: int = 60) -> None:
        if not server_id:
            raise ValueError("MEMORY_IAM_SERVER_ID 未设置")
        if not allowed:
            raise ValueError("MEMORY_IAM_ALLOWED_PRINCIPALS 未设置, 拒绝启动 (否则任何 AWS 账号都能调用)")
        self.server_id = server_id
        self.allowed = [a.strip() for a in allowed if a.strip()]
        self._http = http
        self.cache_seconds = cache_seconds
        self._cache: Dict[str, tuple] = {}

    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.AsyncClient(timeout=5)
        return self._http

    def allowed_principal(self, principal: str) -> bool:
        return any(fnmatch.fnmatchcase(principal, pat) for pat in self.allowed)

    def _parse(self, raw: str) -> Dict[str, Any]:
        try:
            doc = json.loads(base64.urlsafe_b64decode(raw.encode() + b"=" * (-len(raw) % 4)))
            url, headers, body = doc["url"], doc["headers"], doc["body"]
        except Exception:
            raise IamAuthError(401, "invalid iam proof")
        if not isinstance(headers, dict) or body != _STS_BODY:
            raise IamAuthError(401, "invalid iam proof")
        u = urlparse(url)
        if u.scheme != "https" or not _STS_HOST.match(u.hostname or "") or u.path not in ("", "/") \
                or u.query or u.port not in (None, 443):
            raise IamAuthError(401, "iam proof must target an AWS STS endpoint")
        h = {k.lower(): v for k, v in headers.items()}
        if h.get(SERVER_ID_HEADER.lower()) != self.server_id:
            raise IamAuthError(401, "iam proof is for a different server")
        signed = re.search(r"SignedHeaders=([^,\s]+)", h.get("authorization", ""))
        if not signed or SERVER_ID_HEADER.lower() not in signed.group(1).split(";"):
            raise IamAuthError(401, "server id header must be signed")
        return {"url": url, "headers": headers, "body": body}

    async def verify(self, raw: Optional[str]) -> Caller:
        if not raw:
            raise IamAuthError(401, "missing iam proof")
        key = hashlib.sha256(raw.encode()).hexdigest()
        hit = self._cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        req = self._parse(raw)
        try:
            resp = await self._client().post(req["url"], headers=req["headers"], content=req["body"])
        except Exception as exc:  # noqa: BLE001
            raise IamAuthError(503, "sts unavailable") from exc
        if resp.status_code != 200:
            raise IamAuthError(401, "sts rejected the iam proof")
        try:
            root = ET.fromstring(resp.text)
            ns = {"s": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
            find = (lambda t: root.find(f".//s:{t}", ns)) if ns else (lambda t: root.find(f".//{t}"))
            arn, account = find("Arn").text, find("Account").text
        except Exception:
            raise IamAuthError(401, "unexpected sts response")
        caller = Caller(arn=arn, principal=normalize_principal(arn), account=account)
        if not self.allowed_principal(caller.principal):
            raise IamAuthError(403, "caller not allowed")
        self._cache[key] = (time.monotonic() + self.cache_seconds, caller)
        if len(self._cache) > 10000:
            self._cache.clear()
        return caller
