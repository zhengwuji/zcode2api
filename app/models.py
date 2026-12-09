"""账号、多租户子 Key 与审计日志数据模型。"""

from __future__ import annotations

import base64
import json
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field

PROVIDERS = ("zai", "bigmodel")

LB_STRATEGIES = (
    "round_robin",     # 经典轮询（含模型配额优先）
    "weighted_quota",  # 按当前模型剩余额度加权优先
    "least_inflight",  # 最少在途并发优先
    "sticky",          # 会话粘性路由（提升上游 Prompt Cache 命中率）
    "expire_first",    # 优先消耗即将到期的套餐配额
)


class Status:
    """账号运行状态。"""

    ACTIVE = "active"        # 正常，可参与轮询
    EXHAUSTED = "exhausted"  # 额度用完
    COOLING = "cooling"      # 临时限流（冷却中）
    INVALID = "invalid"      # 凭证失效 / 鉴权失败
    DISABLED = "disabled"    # 手动禁用

    MANAGEABLE = (ACTIVE, COOLING, EXHAUSTED)


def _account_id(name: str) -> str:
    safe = "".join(c if c.isalnum() else "-" for c in (name or "account").lower())
    safe = safe.strip("-")[:32] or "account"
    return f"{safe}-{secrets.token_hex(4)}"


def extract_jwt_exp(jwt_token: str | None) -> float | None:
    """解析 JWT 荷载中的 exp 过期时间戳（秒），无则返 None。"""
    if not jwt_token or jwt_token.count(".") != 2:
        return None
    try:
        seg = jwt_token.split(".")[1]
        seg += "=" * ((4 - len(seg) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8", "ignore"))
        exp = payload.get("exp")
        if exp is None:
            return None
        val = float(exp)
        return val / 1000.0 if val > 1e12 else val
    except Exception:
        return None


@dataclass
class Account:
    """单个可轮询的账号凭证 + 运行时状态。"""

    id: str
    name: str
    provider: str
    mode: str  # "jwt" | "apiKey"
    jwt_token: str | None = None
    api_key: str | None = None
    enabled: bool = True
    status: str = Status.ACTIVE

    # 额度快照：{ model_show_name: {total, used, remaining, expires_at} }
    quota: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)        # 当前激活方案
    usage: dict = field(default_factory=dict)       # 近期用量原始数据

    use_count: int = 0
    fail_count: int = 0
    consecutive_errors: int = 0                     # 连续失败次数（用于指数退避冷却）
    last_used_at: float | None = None
    last_checked_at: float | None = None
    cooling_until: float | None = None
    last_error: str | None = None
    created_at: float = field(default_factory=time.time)

    # 账户可读身份信息
    email: str = ""
    phone: str = ""
    avatar: str = ""
    display_name: str = ""
    user_id: str = ""

    # 防风控独立指纹 & 独立代理 & 分组隔离
    device_mid: str = ""
    proxy_url: str = ""
    group_name: str = "default"
    jwt_expires_at: float | None = None

    # 当前使用与切换状态记录
    is_current: bool = False
    last_switch_reason: str = ""
    last_switched_at: float | None = None

    # 仅内存态：当前在途请求数（不入库）
    inflight: int = field(default=0, repr=False, compare=False)

    @staticmethod
    def create(
        provider: str,
        name: str,
        secret: str,
        group_name: str = "default",
        proxy_url: str = "",
    ) -> "Account":
        secret = (secret or "").strip()
        is_jwt = secret.count(".") == 2
        return Account(
            id=_account_id(name),
            name=name or f"{provider}-account",
            provider=provider,
            mode="jwt" if is_jwt else "apiKey",
            jwt_token=secret if is_jwt else None,
            api_key=None if is_jwt else secret,
            device_mid=str(uuid.uuid4()),
            proxy_url=(proxy_url or "").strip(),
            group_name=(group_name or "default").strip() or "default",
            jwt_expires_at=extract_jwt_exp(secret) if is_jwt else None,
        )

    def ensure_device_mid(self) -> str:
        """确保每个账号都拥有唯一持久化的设备指纹，防止多号共用指纹连坐风控。"""
        if not self.device_mid or len(self.device_mid) < 8:
            self.device_mid = str(uuid.uuid4())
        return self.device_mid

    def refresh_jwt_exp(self) -> float | None:
        if self.mode == "jwt" and self.jwt_token:
            self.jwt_expires_at = extract_jwt_exp(self.jwt_token)
        else:
            self.jwt_expires_at = None
        return self.jwt_expires_at

    @property
    def secret(self) -> str | None:
        return self.jwt_token if self.mode == "jwt" else self.api_key

    def is_selectable(self, now: float | None = None) -> bool:
        """是否可被轮询选中。"""
        if not self.enabled or self.status in (Status.DISABLED, Status.INVALID):
            return False
        if self.status == Status.EXHAUSTED:
            return False
        if self.status == Status.COOLING:
            now = now or time.time()
            return bool(self.cooling_until and now >= self.cooling_until)
        return True

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("inflight", None)
        return d

    @staticmethod
    def from_dict(data: dict) -> "Account":
        known = {f for f in Account.__dataclass_fields__ if f != "inflight"}  # type: ignore[attr-defined]
        acc = Account(**{k: v for k, v in data.items() if k in known})
        acc.ensure_device_mid()
        if acc.jwt_expires_at is None and acc.mode == "jwt" and acc.jwt_token:
            acc.refresh_jwt_exp()
        return acc

    def public_view(self) -> dict:
        """返回给前端的视图（脱敏 token）。"""
        secret = self.secret or ""
        masked = secret if len(secret) <= 16 else f"{secret[:8]}…{secret[-6:]}"
        now = time.time()
        jwt_days_left: float | None = None
        if self.jwt_expires_at:
            jwt_days_left = round((self.jwt_expires_at - now) / 86400.0, 2)
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "mode": self.mode,
            "token_masked": masked,
            "email": self.email,
            "phone": self.phone,
            "avatar": self.avatar,
            "display_name": self.display_name,
            "user_id": self.user_id,
            "device_mid": self.device_mid,
            "proxy_url": self.proxy_url,
            "group_name": self.group_name or "default",
            "jwt_expires_at": self.jwt_expires_at,
            "jwt_days_left": jwt_days_left,
            "inflight": self.inflight,
            "enabled": self.enabled,
            "status": self.effective_status(now),
            "quota": self.quota,
            "plan": self.plan,
            "use_count": self.use_count,
            "fail_count": self.fail_count,
            "consecutive_errors": self.consecutive_errors,
            "last_used_at": self.last_used_at,
            "last_checked_at": self.last_checked_at,
            "cooling_until": self.cooling_until,
            "last_error": self.last_error,
            "created_at": self.created_at,
            "is_current": self.is_current,
            "last_switch_reason": self.last_switch_reason,
            "last_switched_at": self.last_switched_at,
        }

    def effective_status(self, now: float | None = None) -> str:
        """考虑冷却到期后的实时状态。"""
        if self.status == Status.COOLING:
            now = now or time.time()
            if self.cooling_until and now >= self.cooling_until:
                return Status.ACTIVE
        return self.status


@dataclass
class ApiKeyItem:
    """多租户子网关 API Key。"""

    id: str
    name: str
    key: str
    enabled: bool = True
    allowed_models: list[str] = field(default_factory=list)   # 空列表表示全部允许
    allowed_groups: list[str] = field(default_factory=list)   # 空列表表示全部分组允许
    rpm_limit: int = 0                                        # 0 表示不限速
    max_tokens: int = 0                                       # 0 表示不限额
    used_tokens: int = 0
    request_count: int = 0
    expires_at: float | None = None
    created_at: float = field(default_factory=time.time)
    last_used_at: float | None = None
    note: str = ""

    @staticmethod
    def create(
        name: str,
        key: str | None = None,
        allowed_models: list[str] | None = None,
        allowed_groups: list[str] | None = None,
        rpm_limit: int = 0,
        max_tokens: int = 0,
        expires_at: float | None = None,
        note: str = "",
    ) -> "ApiKeyItem":
        return ApiKeyItem(
            id=f"key-{secrets.token_hex(6)}",
            name=(name or "子密钥").strip(),
            key=(key or f"sk-zc-{secrets.token_hex(16)}").strip(),
            allowed_models=[m.strip() for m in (allowed_models or []) if m and m.strip()],
            allowed_groups=[g.strip() for g in (allowed_groups or []) if g and g.strip()],
            rpm_limit=max(0, int(rpm_limit or 0)),
            max_tokens=max(0, int(max_tokens or 0)),
            expires_at=expires_at,
            note=(note or "").strip(),
        )

    def is_valid(self, now: float | None = None) -> bool:
        if not self.enabled:
            return False
        now = now or time.time()
        if self.expires_at and now > self.expires_at:
            return False
        if self.max_tokens > 0 and self.used_tokens >= self.max_tokens:
            return False
        return True

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(data: dict) -> "ApiKeyItem":
        known = set(ApiKeyItem.__dataclass_fields__)  # type: ignore[attr-defined]
        return ApiKeyItem(**{k: v for k, v in data.items() if k in known})

    def public_view(self, reveal_key: bool = False) -> dict:
        k = self.key
        masked = k if (reveal_key or len(k) <= 14) else f"{k[:10]}…{k[-4:]}"
        return {
            **self.to_dict(),
            "key": k if reveal_key else masked,
            "key_masked": masked,
            "is_valid": self.is_valid(),
        }
