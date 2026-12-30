"""jwt 模式 (Keycloak / OIDC): 验签、iss/aud/azp/exp 校验, 用户只取自 token。

用本地 RSA 密钥签发 token, 并在 127.0.0.1 起一个假的 Keycloak
(/.well-known/openid-configuration + JWKS), 走真实的 PyJWKClient 发现流程。
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from memory_service import api
from memory_service.auth import JwtAuth, JwtVerifier
from tests.conftest import RecordingSink

pytestmark = pytest.mark.anyio

KID = "k1"
PRIV = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def idp():
    """假 Keycloak: issuer = http://127.0.0.1:<port>/realms/acme"""
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(PRIV.public_key()))
    jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})
    state = {"hits": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            base = f"http://127.0.0.1:{self.server.server_port}/realms/acme"
            if self.path == "/realms/acme/.well-known/openid-configuration":
                body = {"issuer": base, "jwks_uri": base + "/protocol/openid-connect/certs"}
            elif self.path == "/realms/acme/protocol/openid-connect/certs":
                state["hits"] += 1
                body = {"keys": [jwk]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield {"issuer": f"http://127.0.0.1:{srv.server_port}/realms/acme", "state": state}
    srv.shutdown()


def token(idp, key=PRIV, **over):
    now = int(time.time())
    claims = {"iss": idp["issuer"], "sub": "u-123", "aud": "memory-api", "azp": "agent-app",
              "iat": now, "exp": now + 300, "preferred_username": "alice"}
    claims.update(over)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


@pytest.fixture
async def make_client(fake, idp):
    clients = []

    async def _make(**auth_kw):
        kw = {"audience": ["memory-api"]}
        kw.update(auth_kw.pop("verifier", {}))
        verifier = JwtVerifier(issuer=idp["issuer"], **kw)
        authn = JwtAuth(verifier, **auth_kw)
        sink = RecordingSink()
        app = api.build_app(sink=sink, mcp_enabled=False, authenticator=authn)
        cm = app.app.router.lifespan_context(app.app)
        await cm.__aenter__()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients.append((c, cm))
        return c, sink
    yield _make
    for c, cm in clients:
        await c.aclose()
        await cm.__aexit__(None, None, None)


async def post_event(c, tok, extra_headers=None):
    h = {"Authorization": f"Bearer {tok}", **(extra_headers or {})}
    return await c.post("/v1/events", headers=h,
                        json={"messages": [{"role": "user", "content": "hi"}]})


async def test_user_comes_from_sub_and_header_is_ignored(make_client, idp):
    c, sink = await make_client()
    r = await post_event(c, token(idp), {"X-Mem0-User-Id": "someone-else"})
    assert r.status_code == 202
    assert sink.events[0]["user_id"] == "u-123"


async def test_custom_user_claim(make_client, idp):
    c, sink = await make_client(user_claim="preferred_username")
    assert (await post_event(c, token(idp))).status_code == 202
    assert sink.events[0]["user_id"] == "alice"


@pytest.mark.parametrize("over,status", [
    ({"exp": int(time.time()) - 3600}, 401),          # 过期
    ({"iss": "https://evil/realms/acme"}, 401),       # issuer 不对
    ({"aud": "other-api"}, 401),                      # audience 不对
    ({"exp": None}, 401),                             # 缺 exp
    ({"sub": None}, 403),                             # 没有用户 claim
    ({"sub": "bad user;"}, 403),                      # 用户 ID 含非法字符
])
async def test_rejected_tokens(make_client, idp, over, status):
    c, sink = await make_client()
    r = await post_event(c, token(idp, **over))
    assert r.status_code == status, r.text
    assert sink.events == []


async def test_wrong_signing_key(make_client, idp):
    c, _ = await make_client()
    assert (await post_event(c, token(idp, key=OTHER))).status_code == 401


async def test_alg_none_and_hs256_rejected(make_client, idp):
    c, _ = await make_client()
    now = int(time.time())
    claims = {"iss": idp["issuer"], "sub": "u", "aud": "memory-api", "iat": now, "exp": now + 60}
    unsigned = jwt.encode(claims, None, algorithm="none")
    hs = jwt.encode(claims, "secret", algorithm="HS256", headers={"kid": KID})
    assert (await post_event(c, unsigned)).status_code == 401
    assert (await post_event(c, hs)).status_code == 401


async def test_missing_bearer(make_client):
    c, _ = await make_client()
    r = await c.post("/v1/retrieve", json={"query": "x"})
    assert r.status_code == 401


async def test_allowed_clients(make_client, idp):
    c, _ = await make_client(allowed_clients=["agent-app"])
    assert (await post_event(c, token(idp))).status_code == 202
    assert (await post_event(c, token(idp, azp="random-client"))).status_code == 403


async def test_users_isolated_with_jwt(make_client, idp):
    c, _ = await make_client()
    await post_event(c, token(idp, sub="u-a"))
    r = await c.post("/v1/retrieve", headers={"Authorization": f"Bearer {token(idp, sub='u-b')}"},
                     json={"query": "hi"})
    assert r.json()["results"] == []
    r = await c.post("/v1/retrieve", headers={"Authorization": f"Bearer {token(idp, sub='u-a')}"},
                     json={"query": "hi"})
    assert len(r.json()["results"]) == 1


async def test_jwks_is_cached(make_client, idp):
    c, _ = await make_client()
    before = idp["state"]["hits"]
    for _ in range(5):
        assert (await post_event(c, token(idp))).status_code == 202
    assert idp["state"]["hits"] - before == 1


async def test_malformed_token_is_401(make_client):
    c, _ = await make_client()
    r = await c.post("/v1/retrieve", headers={"Authorization": "Bearer a.b.c"}, json={"query": "x"})
    assert r.status_code == 401


async def test_idp_unreachable_is_503(fake, idp):
    # 端口 9 (discard) 上没有服务: JWKS 取不到, 应是 503 而不是"token 无效"
    verifier = JwtVerifier(issuer=idp["issuer"], audience=["memory-api"],
                           jwks_url="http://127.0.0.1:9/certs")
    app = api.build_app(sink=RecordingSink(), mcp_enabled=False, authenticator=JwtAuth(verifier))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/retrieve", headers={"Authorization": f"Bearer {token(idp)}"},
                         json={"query": "x"})
    assert r.status_code == 503


def test_jwt_mode_requires_audience_or_clients(idp):
    with pytest.raises(ValueError):
        JwtAuth(JwtVerifier(issuer=idp["issuer"]))


def test_env_selects_jwt(monkeypatch, idp):
    from memory_service.auth import authenticator_from_env

    monkeypatch.setenv("OIDC_ISSUER", idp["issuer"])
    monkeypatch.setenv("OIDC_AUDIENCE", "memory-api")
    monkeypatch.delenv("MEMORY_AUTH_MODE", raising=False)
    assert isinstance(authenticator_from_env(), JwtAuth)


def test_client_token_provider_called_per_request():
    from memory_service.client import MemoryServiceClient

    seen = []
    n = iter(range(100))

    def handler(req):
        seen.append(req.headers["authorization"])
        return httpx.Response(200, json={"results": []})
    c = MemoryServiceClient("http://m", token_provider=lambda: f"jwt-{next(n)}",
                            transport=httpx.MockTransport(handler))
    c.retrieve("a")
    c.retrieve("b")
    assert seen == ["Bearer jwt-0", "Bearer jwt-1"]
    assert "x-mem0-user-id" not in {k.lower() for k in c._http.headers}
