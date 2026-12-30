"""ASGI 鉴权中间件。/health 免鉴权。四种模式 (MEMORY_AUTH_MODE):

| 模式    | 验证谁                 | 用户 ID 来源          |
| jwt     | 终端用户 (OIDC JWT)    | JWT 的 sub            |
| iam     | 调用方 IAM 角色        | 请求头 X-Mem0-User-Id |
| iam+jwt | IAM 角色 + 用户 JWT    | JWT 的 sub            |
| token   | 共享密钥 (开发/测试)   | 请求头 X-Mem0-User-Id |

iam / iam+jwt 见 iam_auth.py: 调用方在 X-Mem0-Iam-Auth 头里放预签名的
sts:GetCallerIdentity, 服务转给 STS 核对。相关环境变量:
  MEMORY_IAM_SERVER_ID            本服务 ID, 调用方签名时必须带上 (防止证明被拿去冒用)
  MEMORY_IAM_ALLOWED_PRINCIPALS   允许的角色 ARN, 逗号分隔, 支持 * 通配

jwt (企业推荐, 配合 Keycloak 等 OIDC IdP)
    调用方把**终端用户的 access token** 原样放在 ``Authorization: Bearer``。
    服务用 IdP 的 JWKS 验签, 校验 iss / aud / exp, 用户 ID 取自 token 的
    claim (默认 ``sub``)。请求头里的 X-Mem0-User-Id 一律忽略。

token (服务间共享密钥, 仅适合内网 / 测试)
    ``Authorization: Bearer <共享 token>`` + 受信请求头 ``X-Mem0-User-Id``,
    由调用方 (Agent 运行时 / Gateway 拦截器) 负责写入已认证用户。

两种模式下, agent 维度都取自 ``X-Mem0-Agent-Id`` (可选); 请求体和工具参数里的
身份字段永远不被信任。

环境变量:
  MEMORY_AUTH_MODE      jwt | token。不设时: 有 OIDC_ISSUER 用 jwt, 否则 token
  OIDC_ISSUER           例如 https://sso.example.com/realms/acme (须与 token 的 iss 完全一致)
  OIDC_AUDIENCE         期望的 aud, 逗号分隔; 不设则不校验 aud (须配 OIDC_ALLOWED_CLIENTS)
  OIDC_ALLOWED_CLIENTS  允许的 azp (Keycloak client id), 逗号分隔, 可选
  OIDC_JWKS_URL         可选, 不设则从 {issuer}/.well-known/openid-configuration 发现
  OIDC_USER_CLAIM       默认 sub
  OIDC_LEEWAY           时钟偏差容忍秒数, 默认 30
  MEMORY_API_TOKEN      token 模式的共享密钥
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import urllib.request
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Protocol, Sequence

from . import core
from .iam_auth import IAM_HEADER, Caller, IamAuthError, IamVerifier

log = logging.getLogger("memory-service.auth")
ASGIApp = Callable[..., Awaitable[None]]

DEFAULT_ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "ES256", "ES384")


class AuthError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Authenticator(Protocol):
    async def authenticate(self, headers: Dict[bytes, bytes]) -> core.Identity: ...


def _bearer(headers: Dict[bytes, bytes]) -> bytes:
    auth = headers.get(b"authorization", b"")
    if not auth.startswith(b"Bearer ") or not auth[7:].strip():
        raise AuthError(401, "unauthorized")
    return auth[7:].strip()


def _agent_id(headers: Dict[bytes, bytes], agent_header: bytes) -> Optional[str]:
    agent = headers.get(agent_header, b"").decode("utf-8", "replace").strip()
    if agent and not core.valid_id(agent):
        raise AuthError(400, "invalid agent id header")
    return agent or None


# --------------------------------------------------------------------------- #
# token 模式
# --------------------------------------------------------------------------- #
class SharedTokenAuth:
    def __init__(self, token: str, user_header: str = "X-Mem0-User-Id",
                 agent_header: str = "X-Mem0-Agent-Id") -> None:
        if not token:
            raise ValueError("MEMORY_API_TOKEN 未设置, 拒绝启动")
        self.token = token.encode()
        self.user_header = user_header.lower().encode()
        self.agent_header = agent_header.lower().encode()

    async def authenticate(self, headers: Dict[bytes, bytes]) -> core.Identity:
        if not hmac.compare_digest(_bearer(headers), self.token):
            raise AuthError(401, "unauthorized")
        user = headers.get(self.user_header, b"").decode("utf-8", "replace").strip()
        if not core.valid_id(user):
            raise AuthError(400, "missing or invalid user id header")
        return core.Identity(user_id=user, agent_id=_agent_id(headers, self.agent_header))


# --------------------------------------------------------------------------- #
# jwt 模式
# --------------------------------------------------------------------------- #
def _split(value: Optional[str]) -> list:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def discover_jwks_url(issuer: str, timeout: float = 5.0) -> str:
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - 管理员配置的 IdP 地址
        doc = json.load(resp)
    if doc.get("issuer") != issuer:
        raise ValueError(f"OIDC discovery issuer 不匹配: {doc.get('issuer')!r} != {issuer!r}")
    return doc["jwks_uri"]


class JwtVerifier:
    """验签 + 标准 claim 校验。签名 key 来自 JWKS (PyJWKClient 带缓存)。"""

    def __init__(
        self,
        issuer: str,
        audience: Sequence[str] = (),
        jwks_url: Optional[str] = None,
        algorithms: Iterable[str] = DEFAULT_ALGORITHMS,
        leeway: int = 30,
        key_resolver: Optional[Callable[[str], Any]] = None,
    ) -> None:
        import jwt  # PyJWT

        if not issuer:
            raise ValueError("OIDC_ISSUER 未设置")
        self._jwt = jwt
        self.issuer = issuer
        self.audience = list(audience)
        self.algorithms = list(algorithms)
        self.leeway = leeway
        self._jwks_url = jwks_url
        self._client = None
        self._resolver = key_resolver  # 测试注入: token -> key

    def _key_for(self, token: str):
        if self._resolver is not None:
            return self._resolver(token)
        if self._client is None:
            url = self._jwks_url or discover_jwks_url(self.issuer)
            self._client = self._jwt.PyJWKClient(url, cache_keys=True, lifespan=600, timeout=5)
        return self._client.get_signing_key_from_jwt(token).key

    def verify(self, token: str) -> Dict[str, Any]:
        jwt = self._jwt
        try:
            key = self._key_for(token)
            return jwt.decode(
                token,
                key,
                algorithms=self.algorithms,
                audience=self.audience or None,
                issuer=self.issuer,
                leeway=self.leeway,
                options={
                    "require": ["exp", "iat", "iss"],
                    "verify_aud": bool(self.audience),
                },
            )
        except jwt.PyJWKClientConnectionError:
            raise  # IdP 不可达: 由中间件返回 503, 不当成 token 无效
        except jwt.PyJWTError as exc:
            raise AuthError(401, "invalid token") from exc


class JwtAuth:
    def __init__(self, verifier: JwtVerifier, user_claim: str = "sub",
                 allowed_clients: Sequence[str] = (), agent_header: str = "X-Mem0-Agent-Id") -> None:
        if not verifier.audience and not allowed_clients:
            raise ValueError("jwt 模式需要 OIDC_AUDIENCE 或 OIDC_ALLOWED_CLIENTS, 否则任何 client 的 token 都能用")
        self.verifier = verifier
        self.user_claim = user_claim
        self.allowed_clients = set(allowed_clients)
        self.agent_header = agent_header.lower().encode()

    async def authenticate(self, headers: Dict[bytes, bytes]) -> core.Identity:
        token = _bearer(headers).decode("ascii", "replace")
        # 首次取 JWKS 是网络请求, 放线程里
        claims = await asyncio.to_thread(self.verifier.verify, token)
        if self.allowed_clients and claims.get("azp") not in self.allowed_clients:
            raise AuthError(403, "client not allowed")
        user = claims.get(self.user_claim)
        if not isinstance(user, str) or not core.valid_id(user):
            raise AuthError(403, f"token has no usable '{self.user_claim}' claim")
        return core.Identity(user_id=user, agent_id=_agent_id(headers, self.agent_header))


# --------------------------------------------------------------------------- #
# iam / iam+jwt 模式
# --------------------------------------------------------------------------- #
def _iam_proof(headers: Dict[bytes, bytes]) -> Optional[str]:
    v = headers.get(IAM_HEADER.lower().encode())
    return v.decode("ascii", "replace").strip() if v else None


async def _verify_iam(verifier: IamVerifier, headers: Dict[bytes, bytes]) -> Caller:
    try:
        return await verifier.verify(_iam_proof(headers))
    except IamAuthError as exc:
        raise AuthError(exc.status, exc.message) from exc


class IamAuth:
    """对标 AgentCore Memory: 只验证调用方的 IAM 角色, 用户 ID 由调用方在请求头里给。

    白名单里的角色可以代表任何用户读写记忆 (与 AgentCore Memory 的 actorId 相同)。
    """

    def __init__(self, verifier: IamVerifier, user_header: str = "X-Mem0-User-Id",
                 agent_header: str = "X-Mem0-Agent-Id") -> None:
        self.verifier = verifier
        self.user_header = user_header.lower().encode()
        self.agent_header = agent_header.lower().encode()

    async def authenticate(self, headers: Dict[bytes, bytes]) -> core.Identity:
        await _verify_iam(self.verifier, headers)
        user = headers.get(self.user_header, b"").decode("utf-8", "replace").strip()
        if not core.valid_id(user):
            raise AuthError(400, "missing or invalid user id header")
        return core.Identity(user_id=user, agent_id=_agent_id(headers, self.agent_header))


class IamJwtAuth:
    """最严格: 调用方 IAM 角色在白名单里, 并且带有效的用户 JWT; 用户 ID 取自 JWT。"""

    def __init__(self, verifier: IamVerifier, jwt_auth: JwtAuth) -> None:
        self.verifier = verifier
        self.jwt_auth = jwt_auth

    async def authenticate(self, headers: Dict[bytes, bytes]) -> core.Identity:
        await _verify_iam(self.verifier, headers)
        return await self.jwt_auth.authenticate(headers)


def _jwt_from_env(agent_header: str) -> JwtAuth:
    verifier = JwtVerifier(
        issuer=os.environ.get("OIDC_ISSUER", "").strip(),
        audience=_split(os.environ.get("OIDC_AUDIENCE")),
        jwks_url=os.environ.get("OIDC_JWKS_URL") or None,
        leeway=int(os.environ.get("OIDC_LEEWAY", "30")),
    )
    return JwtAuth(
        verifier,
        user_claim=os.environ.get("OIDC_USER_CLAIM", "sub"),
        allowed_clients=_split(os.environ.get("OIDC_ALLOWED_CLIENTS")),
        agent_header=agent_header,
    )


def _iam_from_env() -> IamVerifier:
    return IamVerifier(
        server_id=os.environ.get("MEMORY_IAM_SERVER_ID", "").strip(),
        allowed=_split(os.environ.get("MEMORY_IAM_ALLOWED_PRINCIPALS")),
    )


def authenticator_from_env(token: Optional[str] = None) -> Authenticator:
    """按环境变量构造鉴权器。显式传 token 时用 token 模式 (测试 / 兼容)。"""
    user_header = os.environ.get("MEMORY_USER_HEADER", "X-Mem0-User-Id")
    agent_header = os.environ.get("MEMORY_AGENT_HEADER", "X-Mem0-Agent-Id")
    if token is not None:
        return SharedTokenAuth(token, user_header, agent_header)
    mode = os.environ.get("MEMORY_AUTH_MODE", "").strip().lower()
    if not mode:
        mode = "jwt" if os.environ.get("OIDC_ISSUER") else "token"
    if mode == "jwt":
        return _jwt_from_env(agent_header)
    if mode == "iam":
        return IamAuth(_iam_from_env(), user_header, agent_header)
    if mode == "iam+jwt":
        return IamJwtAuth(_iam_from_env(), _jwt_from_env(agent_header))
    if mode == "token":
        return SharedTokenAuth(os.environ.get("MEMORY_API_TOKEN", ""), user_header, agent_header)
    raise ValueError(f"未知的 MEMORY_AUTH_MODE: {mode}")


# --------------------------------------------------------------------------- #
# 中间件
# --------------------------------------------------------------------------- #
async def send_json(send, status: int, body: Dict[str, Any]) -> None:
    payload = json.dumps(body, ensure_ascii=False).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


class AuthMiddleware:
    def __init__(self, app: ASGIApp, authenticator: Authenticator) -> None:
        self.app = app
        self.authenticator = authenticator

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/health":
            await send_json(send, 200, {"status": "ok"})
            return
        try:
            identity = await self.authenticator.authenticate(dict(scope.get("headers") or []))
        except AuthError as exc:
            await send_json(send, exc.status, {"error": exc.message})
            return
        except Exception:  # noqa: BLE001 - 例如 JWKS 取不到
            log.exception("authentication backend error")
            await send_json(send, 503, {"error": "auth backend unavailable"})
            return

        token = core.set_identity(identity)
        try:
            await self.app(scope, receive, send)
        finally:
            core.reset_identity(token)
