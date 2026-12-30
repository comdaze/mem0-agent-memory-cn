"""iam / iam+jwt 模式: 预签名 sts:GetCallerIdentity 证明的生成与校验。

STS 用 httpx.MockTransport 模拟 (只有签名正确时才回 200), 不连 AWS。
"""
from __future__ import annotations

import base64
import json

import boto3
import httpx
import pytest

from memory_service import api
from memory_service.auth import IamAuth, IamJwtAuth
from memory_service.iam_auth import (IAM_HEADER, IamVerifier, build_iam_proof,
                                     normalize_principal)
from tests.conftest import RecordingSink

pytestmark = pytest.mark.anyio
REGION = "cn-northwest-1"
ROLE_ARN = "arn:aws-cn:sts::123456789012:assumed-role/agent-runtime-role/sess-1"
STS_OK = f"""<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<GetCallerIdentityResult><Arn>{ROLE_ARN}</Arn><UserId>AROAEXAMPLE:sess-1</UserId>
<Account>123456789012</Account></GetCallerIdentityResult></GetCallerIdentityResponse>"""


def session():
    return boto3.session.Session(aws_access_key_id="AKIAEXAMPLE", aws_secret_access_key="secret",
                                 aws_session_token="tok", region_name=REGION)


class FakeSts:
    def __init__(self, status=200, body=STS_OK):
        self.calls = []
        self.status, self.body = status, body

    def __call__(self, request: httpx.Request):
        self.calls.append(request)
        assert request.url.host == "sts.cn-northwest-1.amazonaws.com.cn"
        assert "Signature=" in request.headers["authorization"]
        return httpx.Response(self.status, text=self.body)


def verifier(sts, allowed=("arn:aws-cn:iam::123456789012:role/agent-runtime-role",)):
    return IamVerifier("mem0-test", allowed, http=httpx.AsyncClient(transport=httpx.MockTransport(sts)))


def tamper(proof, **changes):
    doc = json.loads(base64.urlsafe_b64decode(proof))
    for k, v in changes.items():
        if k == "headers":
            doc["headers"].update(v)
        else:
            doc[k] = v
    return base64.urlsafe_b64encode(json.dumps(doc).encode()).decode()


def test_normalize_assumed_role():
    assert normalize_principal(ROLE_ARN) == "arn:aws-cn:iam::123456789012:role/agent-runtime-role"
    assert normalize_principal("arn:aws-cn:iam::1:user/bob") == "arn:aws-cn:iam::1:user/bob"


async def test_valid_proof():
    sts = FakeSts()
    c = await verifier(sts).verify(build_iam_proof("mem0-test", REGION, session()))
    assert c.principal.endswith(":role/agent-runtime-role") and c.account == "123456789012"
    signed = sts.calls[0].headers["authorization"]
    assert "x-mem0-server-id" in signed


async def test_cached():
    sts = FakeSts()
    v = verifier(sts)
    p = build_iam_proof("mem0-test", REGION, session())
    await v.verify(p)
    await v.verify(p)
    assert len(sts.calls) == 1


async def test_wildcard_allowlist():
    v = verifier(FakeSts(), allowed=("arn:aws-cn:iam::123456789012:role/agent-*",))
    await v.verify(build_iam_proof("mem0-test", REGION, session()))


@pytest.mark.parametrize("mutate,status", [
    (lambda p: tamper(p, url="https://evil.example.com/"), 401),           # SSRF: 非 STS 地址
    (lambda p: tamper(p, url="http://sts.cn-northwest-1.amazonaws.com.cn/"), 401),  # 非 https
    (lambda p: tamper(p, body="Action=AssumeRole&Version=2011-06-15"), 401),  # 只允许 GetCallerIdentity
    (lambda p: "not-base64!!", 401),
])
async def test_bad_proofs(mutate, status):
    sts = FakeSts()
    with pytest.raises(Exception) as ei:
        await verifier(sts).verify(mutate(build_iam_proof("mem0-test", REGION, session())))
    assert ei.value.status == status
    assert sts.calls == []          # 根本不会转发出去


async def test_proof_for_other_server_rejected():
    with pytest.raises(Exception) as ei:
        await verifier(FakeSts()).verify(build_iam_proof("other-service", REGION, session()))
    assert ei.value.status == 401


async def test_unsigned_server_id_rejected():
    # 签名时没带 server id, 事后补一个头: SignedHeaders 里没有它, 必须拒绝
    p = build_iam_proof("mem0-test", REGION, session())
    doc = json.loads(base64.urlsafe_b64decode(p))
    doc["headers"]["Authorization"] = doc["headers"]["Authorization"].replace(";x-mem0-server-id", "")
    with pytest.raises(Exception) as ei:
        await verifier(FakeSts()).verify(base64.urlsafe_b64encode(json.dumps(doc).encode()).decode())
    assert ei.value.status == 401


async def test_sts_rejects():
    with pytest.raises(Exception) as ei:
        await verifier(FakeSts(status=403, body="<ErrorResponse/>")).verify(
            build_iam_proof("mem0-test", REGION, session()))
    assert ei.value.status == 401


async def test_role_not_allowed():
    v = verifier(FakeSts(), allowed=("arn:aws-cn:iam::123456789012:role/someone-else",))
    with pytest.raises(Exception) as ei:
        await v.verify(build_iam_proof("mem0-test", REGION, session()))
    assert ei.value.status == 403


def test_refuses_empty_allowlist():
    with pytest.raises(ValueError):
        IamVerifier("mem0-test", [])


# ---------------- 接到 API 上 ----------------
@pytest.fixture
async def iam_client(fake):
    app = api.build_app(sink=RecordingSink(), mcp_enabled=False, authenticator=IamAuth(verifier(FakeSts())))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_iam_mode_end_to_end(iam_client):
    proof = build_iam_proof("mem0-test", REGION, session())
    h = {IAM_HEADER: proof, "X-Mem0-User-Id": "alice"}
    r = await iam_client.post("/v1/events", headers=h, json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 202
    r = await iam_client.post("/v1/retrieve", headers=h, json={"query": "hi"})
    assert [x["memory"] for x in r.json()["results"]] == ["hi"]
    r = await iam_client.post("/v1/retrieve", headers={**h, "X-Mem0-User-Id": "bob"}, json={"query": "hi"})
    assert r.json()["results"] == []


async def test_iam_mode_requires_proof_and_user(iam_client):
    assert (await iam_client.post("/v1/retrieve", headers={"X-Mem0-User-Id": "a"}, json={"query": "x"})).status_code == 401
    proof = build_iam_proof("mem0-test", REGION, session())
    assert (await iam_client.post("/v1/retrieve", headers={IAM_HEADER: proof}, json={"query": "x"})).status_code == 400


async def test_iam_jwt_needs_both(fake):
    class FakeJwt:
        async def authenticate(self, headers):
            from memory_service import core
            from memory_service.auth import AuthError

            if headers.get(b"authorization") != b"Bearer good":
                raise AuthError(401, "invalid token")
            return core.Identity(user_id="from-jwt")

    app = api.build_app(sink=RecordingSink(), mcp_enabled=False,
                        authenticator=IamJwtAuth(verifier(FakeSts()), FakeJwt()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        proof = build_iam_proof("mem0-test", REGION, session())
        body = {"messages": [{"role": "user", "content": "x"}]}
        assert (await c.post("/v1/events", headers={"Authorization": "Bearer good"}, json=body)).status_code == 401
        assert (await c.post("/v1/events", headers={IAM_HEADER: proof, "Authorization": "Bearer bad"}, json=body)).status_code == 401
        r = await c.post("/v1/events", headers={IAM_HEADER: proof, "Authorization": "Bearer good",
                                                "X-Mem0-User-Id": "spoofed"}, json=body)
        assert r.status_code == 202


def test_client_sends_iam_header():
    from memory_service.client import MemoryServiceClient

    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, json={"results": []})
    c = MemoryServiceClient("http://m", user_id="alice", iam_server_id="mem0-test", aws_region=REGION,
                            aws_session=session(), transport=httpx.MockTransport(handler))
    c.retrieve("q")
    assert IAM_HEADER.lower() in seen and "authorization" not in seen
    assert seen["x-mem0-user-id"] == "alice"
