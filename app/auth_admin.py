"""鉴权依赖：后台管理密钥（含防爆破限流）+ 网关主密钥 / 多租户子密钥（含 RPM 与配额校验）。"""

from __future__ import annotations

import hmac
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import Header, HTTPException, Query, Request, status

from . import settings
from .models import ApiKeyItem
from .store import store

_rate_lock = threading.Lock()
_admin_fail_hits: dict[str, deque[float]] = defaultdict(deque)
_key_rpm_hits: dict[str, deque[float]] = defaultdict(deque)


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_admin_rate_limit(ip: str) -> None:
    now = time.time()
    window = settings.ADMIN_LOGIN_WINDOW
    max_attempts = settings.ADMIN_LOGIN_MAX_ATTEMPTS
    with _rate_lock:
        q = _admin_fail_hits[ip]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= max_attempts:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"管理密码错误次数过多，请 {int(window - (now - q[0]))} 秒后再试",
            )


def _record_admin_fail(ip: str) -> None:
    with _rate_lock:
        _admin_fail_hits[ip].append(time.time())


def _clear_admin_fail(ip: str) -> None:
    with _rate_lock:
        _admin_fail_hits.pop(ip, None)


async def verify_admin_key(
    request: Request,
    authorization: str | None = Header(default=None),
    app_key: str | None = Query(default=None),
) -> None:
    """校验后台管理密钥（含按 IP 的滑动窗口防爆破保护）。"""
    ip = _client_ip(request)
    _check_admin_rate_limit(ip)

    key = store.admin_key()
    if not key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未配置后台密钥")

    token = _extract_bearer(authorization) or app_key
    if token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少鉴权凭证")
    if not hmac.compare_digest(token, key):
        _record_admin_fail(ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "鉴权凭证无效")
    _clear_admin_fail(ip)


@dataclass
class GatewayAuthContext:
    """网关鉴权上下文：标识当前请求使用的是主密钥还是多租户子密钥。"""

    is_master: bool = True
    api_key_item: ApiKeyItem | None = None

    @property
    def key_id(self) -> str:
        return self.api_key_item.id if self.api_key_item else "master"

    @property
    def key_name(self) -> str:
        return self.api_key_item.name if self.api_key_item else "Master Key"

    @property
    def allowed_groups(self) -> list[str]:
        if self.api_key_item and self.api_key_item.allowed_groups:
            return list(self.api_key_item.allowed_groups)
        return []

    def check_model_allowed(self, requested_model: str, mapped_model: str) -> None:
        if not self.api_key_item or not self.api_key_item.allowed_models:
            return
        allowed_lower = {m.lower() for m in self.api_key_item.allowed_models}
        if requested_model.lower() not in allowed_lower and mapped_model.lower() not in allowed_lower:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"当前 API Key 无权访问模型 {requested_model}",
            )

    def check_quota(self) -> None:
        if not self.api_key_item:
            return
        item = self.api_key_item
        if not item.enabled:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "API Key 已被禁用")
        now = time.time()
        if item.expires_at and now > item.expires_at:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "API Key 已过期")
        if item.max_tokens > 0 and item.used_tokens >= item.max_tokens:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "API Key 分配的 Token 配额已用尽")

    def consume_rpm(self) -> None:
        """在模型权限校验通过后再扣减 RPM 滑动窗口配额，避免被 403 拒绝的请求误耗限速额度。"""
        if not self.api_key_item or self.api_key_item.rpm_limit <= 0:
            return
        item = self.api_key_item
        now = time.time()
        with _rate_lock:
            q = _key_rpm_hits[item.id]
            while q and now - q[0] > 60.0:
                q.popleft()
            if len(q) >= item.rpm_limit:
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"触发 API Key 限速 ({item.rpm_limit} RPM)",
                )
            q.append(now)

    def check_rpm_and_quota(self) -> None:
        self.check_quota()
        self.consume_rpm()

    def record_usage(self, total_tokens: int) -> None:
        if self.api_key_item:
            store.record_api_key_usage(self.api_key_item.id, total_tokens)


async def verify_gateway_key(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
) -> GatewayAuthContext:
    """校验网关访问密钥（同时支持主 gateway_key 与多租户子 Key）。"""
    master_key = store.gateway_key()
    token = _extract_bearer(authorization) or (x_api_key.strip() if x_api_key else None)

    if not master_key and not store.list_api_keys():
        return GatewayAuthContext(is_master=True)

    if token is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少 API Key")

    if master_key and hmac.compare_digest(token, master_key):
        return GatewayAuthContext(is_master=True)

    sub_item = store.find_api_key_by_secret(token)
    if sub_item is not None:
        ctx = GatewayAuthContext(is_master=False, api_key_item=sub_item)
        ctx.check_quota()
        return ctx

    raise HTTPException(status.HTTP_403_FORBIDDEN, "API Key 无效")
