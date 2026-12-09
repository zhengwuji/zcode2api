"""账号、多租户密钥、路由规则、告警配置与调用审计的持久化存储（SQLite）。

性能优化：
- 线程局部复用 SQLite WAL 连接，避免高频建连开销；
- 本地凭据探测采用 mtime 缓存，消除前端轮询引发的重复磁盘/解密 I/O；
- 启动期零阻塞网络调用，联网身份补全移至异步后台任务。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import settings
from .models import LB_STRATEGIES, PROVIDERS, Account, ApiKeyItem, Status

_TBL = "accounts"
_META = "meta"
_KEYS_TBL = "api_keys"
_LOGS_TBL = "request_logs"

DEFAULT_MODEL_ROUTES: dict[str, Any] = {
    "aliases": {
        "glm-5.3": "GLM-5.3",
        "glm-5.3-flash": "GLM-5.3-Flash",
        "glm-5.2": "GLM-5.2",
        "glm-5-turbo": "GLM-5-Turbo",
        "glm-turbo": "GLM-5-Turbo",
        "glm-5.1": "GLM-5.1",
        "glm-4.7": "GLM-4.7",
        "glm-4-plus": "GLM-5.3",
        "glm-4-flash": "GLM-5.3-Flash",
        "claude-3-7-sonnet-20250219": "GLM-5.3",
        "claude-sonnet-4-5": "GLM-5.3",
        "claude-3-5-sonnet-20241022": "GLM-5.3",
        "claude-3-5-haiku-20241022": "GLM-5.3-Flash",
        "gpt-4o": "GLM-5.3",
        "gpt-4o-mini": "GLM-5.3-Flash",
    },
    "fallbacks": {
        "GLM-5.3": ["GLM-5.3-Flash", "GLM-5.2"],
        "GLM-5.2": ["GLM-5.3", "GLM-5.3-Flash"],
    },
}

DEFAULT_WEBHOOK_CONFIG: dict[str, Any] = {
    "enabled": False,
    "low_quota_threshold": 500_000,
    "jwt_warn_days": 3,
    "events": [
        "quota_low",
        "account_invalid",
        "jwt_expiring",
        "auto_claim_success",
        "all_exhausted",
    ],
    "targets": [],  # [{"id": "...", "name": "...", "type": "generic|feishu|dingtalk|telegram|bark|wecom", "url": "...", "enabled": true}]
}


class Store:
    """线程安全的账号 / 密钥 / 设置 / 审计日志存储，含多种负载均衡策略。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._local = threading.local()
        self._db_path = settings.DB_PATH
        self._accounts: dict[str, list[Account]] = {p: [] for p in PROVIDERS}
        self._api_keys: dict[str, ApiKeyItem] = {}
        self._settings: dict[str, str] = {}
        self._rotation: dict[str, int] = {p: 0 for p in PROVIDERS}

        # ~/.zcode-proxy/credentials.json mtime 缓存
        self._proxy_cred_mtime: float = -1.0
        self._proxy_cred_token: str = ""

        self._init_db()
        self._load()

    # ── SQLite 线程局部连接池 ─────────────────────────────────────────────────
    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        conn_path = getattr(self._local, "db_path", None)
        if conn is not None and conn_path != settings.DB_PATH:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        if conn is None:
            settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            self._local.conn = conn
            self._local.db_path = settings.DB_PATH
        return conn

    def _init_db(self) -> None:
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS {_META} (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS {_TBL} (
                id          TEXT PRIMARY KEY,
                provider    TEXT NOT NULL,
                name        TEXT,
                mode        TEXT,
                status      TEXT,
                enabled     INTEGER NOT NULL DEFAULT 1,
                created_at  REAL,
                data        TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_acc_provider ON {_TBL} (provider);
            CREATE INDEX IF NOT EXISTS idx_acc_status   ON {_TBL} (status);

            CREATE TABLE IF NOT EXISTS {_KEYS_TBL} (
                id          TEXT PRIMARY KEY,
                key         TEXT UNIQUE NOT NULL,
                name        TEXT,
                enabled     INTEGER NOT NULL DEFAULT 1,
                created_at  REAL,
                data        TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_apikey_secret ON {_KEYS_TBL} (key);

            CREATE TABLE IF NOT EXISTS {_LOGS_TBL} (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              REAL NOT NULL,
                req_id          TEXT NOT NULL,
                protocol        TEXT NOT NULL,
                model           TEXT NOT NULL,
                mapped_model    TEXT,
                provider        TEXT,
                account_id      TEXT,
                account_name    TEXT,
                api_key_id      TEXT,
                api_key_name    TEXT,
                status_code     INTEGER NOT NULL,
                stream          INTEGER NOT NULL DEFAULT 0,
                input_tokens    INTEGER NOT NULL DEFAULT 0,
                output_tokens   INTEGER NOT NULL DEFAULT 0,
                ttft_ms         INTEGER NOT NULL DEFAULT 0,
                duration_ms     INTEGER NOT NULL DEFAULT 0,
                tps             REAL NOT NULL DEFAULT 0,
                switched_count  INTEGER NOT NULL DEFAULT 0,
                error           TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_logs_ts ON {_LOGS_TBL} (ts DESC);
            CREATE INDEX IF NOT EXISTS idx_logs_model ON {_LOGS_TBL} (model);
            """
        )
        defaults = [
            ("admin_key", settings.DEFAULT_ADMIN_KEY),
            ("gateway_key", ""),
            ("quota_refresh_interval", str(settings.QUOTA_REFRESH_INTERVAL)),
            ("lb_strategy", "round_robin"),
            ("global_proxy", settings.GLOBAL_PROXY_URL),
            ("model_routes", json.dumps(DEFAULT_MODEL_ROUTES, ensure_ascii=False)),
            ("webhooks", json.dumps(DEFAULT_WEBHOOK_CONFIG, ensure_ascii=False)),
        ]
        for k, v in defaults:
            conn.execute(f"INSERT OR IGNORE INTO {_META} (key, value) VALUES (?, ?)", (k, v))
        conn.commit()

    def _load(self) -> None:
        conn = self._conn()
        meta_rows = conn.execute(f"SELECT key, value FROM {_META}").fetchall()
        self._settings = {r["key"]: r["value"] for r in meta_rows}
        self._settings.setdefault("admin_key", settings.DEFAULT_ADMIN_KEY)
        current_gw = (self._settings.get("gateway_key") or "").strip()
        if not current_gw:
            current_gw = f"sk-zcode2api-{secrets.token_hex(16)}"
            self._settings["gateway_key"] = current_gw
            self._set_meta("gateway_key", current_gw)
        self._settings.setdefault("quota_refresh_interval", str(settings.QUOTA_REFRESH_INTERVAL))
        self._settings.setdefault("lb_strategy", "round_robin")
        self._settings.setdefault("global_proxy", settings.GLOBAL_PROXY_URL)
        self._settings.setdefault("model_routes", json.dumps(DEFAULT_MODEL_ROUTES, ensure_ascii=False))
        self._settings.setdefault("webhooks", json.dumps(DEFAULT_WEBHOOK_CONFIG, ensure_ascii=False))

        self._accounts = {p: [] for p in PROVIDERS}
        rows = conn.execute(f"SELECT data FROM {_TBL} ORDER BY created_at ASC").fetchall()
        for row in rows:
            try:
                account = Account.from_dict(json.loads(row["data"]))
            except (json.JSONDecodeError, TypeError):
                continue
            if account.secret and account.secret.count(".") == 2 and account.mode != "jwt":
                account.mode = "jwt"
                account.jwt_token = account.secret
                account.api_key = None
                account.refresh_jwt_exp()
                self._persist_account(account)
            if account.provider in self._accounts:
                self._accounts[account.provider].append(account)

        self._api_keys = {}
        key_rows = conn.execute(f"SELECT data FROM {_KEYS_TBL} ORDER BY created_at DESC").fetchall()
        for row in key_rows:
            try:
                item = ApiKeyItem.from_dict(json.loads(row["data"]))
                self._api_keys[item.id] = item
            except (json.JSONDecodeError, TypeError):
                continue

        self._enrich_identities_local()
        self.deduplicate()

    def _enrich_identities_local(self) -> None:
        """纯本地提取（零网络请求）：从 JWT 荷载与本地存档提取邮箱、手机号、昵称、过期时间与独立 device_mid。"""
        try:
            from .zcode_importer import decrypt_zcode_string, derive_zcode_fallback_key

            home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
            key = derive_zcode_fallback_key()
            id_map: dict[str, dict] = {}

            switch_dir = home / ".zcode-switch" / "accounts"
            if switch_dir.exists():
                for f in switch_dir.glob("*.json"):
                    try:
                        txt = f.read_text(encoding="utf-8", errors="ignore")
                        d = json.loads(txt)
                        phones = re.findall(r"1[3-9]\d{9}", txt)
                        phone = phones[0] if phones else ""
                        creds = d.get("credentials") or {}
                        for k, v in creds.items():
                            if "user_info" in k:
                                dec = decrypt_zcode_string(v, key)
                                if dec and dec.startswith("{"):
                                    ui = json.loads(dec)
                                    uid = ui.get("user_id") or ui.get("id")
                                    if uid:
                                        if phone and not ui.get("phone"):
                                            ui["phone"] = phone
                                        id_map[str(uid)] = ui
                    except Exception:
                        pass

            def _b64url(s: str) -> bytes:
                s += "=" * ((4 - len(s) % 4) % 4)
                return base64.urlsafe_b64decode(s)

            for p in PROVIDERS:
                for a in self._accounts[p]:
                    changed = False
                    if not a.device_mid:
                        a.ensure_device_mid()
                        changed = True
                    uid = a.user_id or ""
                    if a.jwt_token and a.jwt_token.count(".") == 2:
                        try:
                            payload = json.loads(_b64url(a.jwt_token.split(".")[1]).decode("utf-8", "ignore"))
                            if not uid:
                                uid = str(payload.get("user_id") or payload.get("sub") or "")
                            if not a.email and payload.get("email"):
                                a.email = str(payload["email"])
                                changed = True
                            if not a.phone and payload.get("phone"):
                                a.phone = str(payload["phone"])
                                changed = True
                            if a.jwt_expires_at is None:
                                a.refresh_jwt_exp()
                                if a.jwt_expires_at is not None:
                                    changed = True
                        except Exception:
                            pass

                    if not uid:
                        for k in id_map:
                            if k[:8] in a.id or k[:8] in a.name:
                                uid = k
                                break

                    if uid:
                        if not a.user_id:
                            a.user_id = uid
                            changed = True
                        info = id_map.get(uid, {})
                        if not a.email and info.get("email"):
                            a.email = str(info["email"])
                            changed = True
                        if not a.phone and info.get("phone"):
                            a.phone = str(info["phone"])
                            changed = True
                        if not a.avatar and (info.get("avatar") or info.get("avatarUrl")):
                            a.avatar = str(info.get("avatar") or info.get("avatarUrl"))
                            changed = True
                        if info.get("displayName") and a.display_name != info.get("displayName"):
                            a.display_name = str(info["displayName"])
                            changed = True
                        elif not a.display_name and (info.get("name") or info.get("username")):
                            a.display_name = str(info.get("name") or info.get("username"))
                            changed = True

                    if not a.email and "@" in a.name:
                        a.email = a.name
                        changed = True

                    if changed:
                        self._persist_account(a)
        except Exception:
            pass

    async def enrich_identities_async(self) -> None:
        """后台异步补全 BigModel 昵称与头像（不阻塞服务启动）。"""
        try:
            from .http_client import http_pool
            from .zcode_importer import decrypt_zcode_string, derive_zcode_fallback_key

            home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
            switch_dir = home / ".zcode-switch" / "accounts"
            if not switch_dir.exists():
                return
            key = derive_zcode_fallback_key()
            client = http_pool.get_client(self.global_proxy())

            for f in switch_dir.glob("*.json"):
                try:
                    d = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
                    creds = d.get("credentials") or {}
                    bm_at = creds.get("oauth:bigmodel:access_token")
                    if not bm_at:
                        continue
                    plain_at = decrypt_zcode_string(bm_at, key)
                    if not plain_at:
                        continue
                    r = await client.get(
                        "https://bigmodel.cn/api/biz/customer/getCustomerInfo",
                        headers={"Authorization": plain_at},
                        timeout=4.0,
                    )
                    if r.status_code != 200:
                        continue
                    c_data = (r.json().get("data") or {})
                    c_num = str(c_data.get("customerNumber") or "")
                    if not c_num:
                        continue
                    nick = c_data.get("nickName") or ""
                    c_name = c_data.get("customerName") or ""
                    disp = f"{nick} ({c_name})".strip() if nick else c_name
                    avatar = c_data.get("avatar") or ""
                    with self._lock:
                        for p in PROVIDERS:
                            for a in self._accounts[p]:
                                if a.user_id == c_num:
                                    changed = False
                                    if disp and a.display_name != disp:
                                        a.display_name = disp
                                        changed = True
                                    if avatar and not a.avatar:
                                        a.avatar = avatar
                                        changed = True
                                    if changed:
                                        self._persist_account(a)
                except Exception:
                    continue
        except Exception:
            pass

    def deduplicate(self) -> int:
        """根据 (provider, user_id/identity, mode) 自动识别并合并重复凭据（保留最新有效的一份）。"""
        with self._lock:
            removed_count = 0
            for p in PROVIDERS:
                seen: dict[tuple[str, str], Account] = {}
                to_remove: list[str] = []
                for a in list(self._accounts[p]):
                    uid = a.user_id or a.email or a.phone or a.name or a.id
                    key = (uid, a.mode)
                    if key in seen:
                        prev = seen[key]
                        if (a.created_at or 0) >= (prev.created_at or 0):
                            to_remove.append(prev.id)
                            seen[key] = a
                        else:
                            to_remove.append(a.id)
                    else:
                        seen[key] = a

                for rid in to_remove:
                    self._delete_account(rid)
                    self._accounts[p] = [a for a in self._accounts[p] if a.id != rid]
                    removed_count += 1
            return removed_count

    def _persist_account(self, account: Account) -> None:
        conn = self._conn()
        conn.execute(
            f"""INSERT OR REPLACE INTO {_TBL}
                (id, provider, name, mode, status, enabled, created_at, data)
                VALUES (?,?,?,?,?,?,?,?)""",
            (
                account.id, account.provider, account.name, account.mode,
                account.status, 1 if account.enabled else 0, account.created_at,
                json.dumps(account.to_dict(), ensure_ascii=False),
            ),
        )
        conn.commit()

    def _delete_account(self, account_id: str) -> None:
        conn = self._conn()
        conn.execute(f"DELETE FROM {_TBL} WHERE id = ?", (account_id,))
        conn.commit()

    def _set_meta(self, key: str, value: str) -> None:
        conn = self._conn()
        conn.execute(f"INSERT OR REPLACE INTO {_META} (key, value) VALUES (?, ?)", (key, value))
        conn.commit()

    def save(self) -> None:
        with self._lock:
            for accounts in self._accounts.values():
                for account in accounts:
                    self._persist_account(account)

    # ── 设置 ─────────────────────────────────────────────────────────────────
    def get_setting(self, key: str, default=None):
        with self._lock:
            if key in self._settings:
                return self._settings[key]
            try:
                row = self._conn().execute(f"SELECT value FROM {_META} WHERE key = ?", (key,)).fetchone()
                if row is not None:
                    self._settings[key] = row["value"]
                    return row["value"]
            except Exception:
                pass
            return default

    def set_setting(self, key: str, value) -> None:
        with self._lock:
            self._settings[key] = str(value)
            self._set_meta(key, str(value))

    def admin_key(self) -> str:
        return str(self.get_setting("admin_key", settings.DEFAULT_ADMIN_KEY) or "")

    def gateway_key(self) -> str:
        with self._lock:
            key = str(self._settings.get("gateway_key", "") or "").strip()
            if not key:
                key = f"sk-zcode2api-{secrets.token_hex(16)}"
                self._settings["gateway_key"] = key
                self._set_meta("gateway_key", key)
            return key

    def regenerate_gateway_key(self) -> str:
        with self._lock:
            key = f"sk-zcode2api-{secrets.token_hex(16)}"
            self._settings["gateway_key"] = key
            self._set_meta("gateway_key", key)
            return key

    def quota_refresh_interval(self) -> int:
        try:
            return max(0, int(self.get_setting("quota_refresh_interval", settings.QUOTA_REFRESH_INTERVAL)))
        except (TypeError, ValueError):
            return settings.QUOTA_REFRESH_INTERVAL

    def auto_claim(self) -> bool:
        return str(self.get_setting("auto_claim", "true")).lower() in ("true", "1", "yes")

    def set_auto_claim(self, enabled: bool) -> None:
        self.set_setting("auto_claim", "true" if enabled else "false")

    def auto_switch(self) -> bool:
        return str(self.get_setting("auto_switch", "true")).lower() in ("true", "1", "yes")

    def set_auto_switch(self, enabled: bool) -> None:
        self.set_setting("auto_switch", "true" if enabled else "false")

    def lb_strategy(self) -> str:
        val = str(self.get_setting("lb_strategy", "round_robin") or "round_robin").strip()
        return val if val in LB_STRATEGIES else "round_robin"

    def set_lb_strategy(self, strategy: str) -> None:
        if strategy not in LB_STRATEGIES:
            raise ValueError(f"不支持的调度策略: {strategy}")
        self.set_setting("lb_strategy", strategy)

    def global_proxy(self) -> str:
        return str(self.get_setting("global_proxy", settings.GLOBAL_PROXY_URL) or "").strip()

    def set_global_proxy(self, proxy_url: str) -> None:
        self.set_setting("global_proxy", (proxy_url or "").strip())

    def model_routes(self) -> dict[str, Any]:
        raw = self.get_setting("model_routes", "")
        try:
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        aliases = dict(DEFAULT_MODEL_ROUTES["aliases"])
        if isinstance(data.get("aliases"), dict):
            aliases.update({str(k).strip().lower(): str(v).strip() for k, v in data["aliases"].items() if k and v})
        fallbacks: dict[str, list[str]] = {}
        src_fb = data.get("fallbacks") if isinstance(data.get("fallbacks"), dict) else DEFAULT_MODEL_ROUTES["fallbacks"]
        for k, v in src_fb.items():
            if isinstance(v, list):
                fallbacks[str(k).strip()] = [str(x).strip() for x in v if x and str(x).strip()]
        return {"aliases": aliases, "fallbacks": fallbacks}

    def set_model_routes(self, routes: dict[str, Any]) -> dict[str, Any]:
        aliases = {}
        for k, v in (routes.get("aliases") or {}).items():
            kk, vv = str(k).strip().lower(), str(v).strip()
            if kk and vv:
                aliases[kk] = vv
        fallbacks = {}
        for k, v in (routes.get("fallbacks") or {}).items():
            kk = str(k).strip()
            if kk and isinstance(v, list):
                fallbacks[kk] = [str(x).strip() for x in v if x and str(x).strip()]
        cleaned = {"aliases": aliases, "fallbacks": fallbacks}
        self.set_setting("model_routes", json.dumps(cleaned, ensure_ascii=False))
        return cleaned

    def webhook_config(self) -> dict[str, Any]:
        raw = self.get_setting("webhooks", "")
        try:
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        merged = dict(DEFAULT_WEBHOOK_CONFIG)
        merged.update(data)
        if not isinstance(merged.get("targets"), list):
            merged["targets"] = []
        if not isinstance(merged.get("events"), list):
            merged["events"] = list(DEFAULT_WEBHOOK_CONFIG["events"])
        return merged

    def set_webhook_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        cur = self.webhook_config()
        if "enabled" in cfg:
            cur["enabled"] = bool(cfg["enabled"])
        if "low_quota_threshold" in cfg:
            cur["low_quota_threshold"] = max(0, int(cfg["low_quota_threshold"] or 0))
        if "jwt_warn_days" in cfg:
            cur["jwt_warn_days"] = max(1, int(cfg["jwt_warn_days"] or 3))
        if "events" in cfg and isinstance(cfg["events"], list):
            cur["events"] = [str(e).strip() for e in cfg["events"] if e]
        if "targets" in cfg and isinstance(cfg["targets"], list):
            clean_targets = []
            for t in cfg["targets"]:
                if not isinstance(t, dict):
                    continue
                url = str(t.get("url") or "").strip()
                if not url:
                    continue
                clean_targets.append({
                    "id": str(t.get("id") or f"wh-{secrets.token_hex(4)}"),
                    "name": str(t.get("name") or "Webhook").strip(),
                    "type": str(t.get("type") or "generic").strip().lower(),
                    "url": url,
                    "enabled": bool(t.get("enabled", True)),
                })
            cur["targets"] = clean_targets
        self.set_setting("webhooks", json.dumps(cur, ensure_ascii=False))
        return cur

    # ── 活动账号与切换记录（mtime 缓存避免频繁解密磁盘）───────────────────────
    def _read_proxy_active_token_cached(self) -> str:
        try:
            home = Path(os.environ.get("USERPROFILE") or os.path.expanduser("~"))
            cred_file = home / ".zcode-proxy" / "credentials.json"
            if not cred_file.exists():
                self._proxy_cred_mtime = -1.0
                self._proxy_cred_token = ""
                return ""
            mtime = cred_file.stat().st_mtime
            if mtime == self._proxy_cred_mtime:
                return self._proxy_cred_token
            from proxy.account_info import get_account_info
            info = get_account_info() or {}
            self._proxy_cred_token = str(info.get("jwt") or info.get("apiKey") or "")
            self._proxy_cred_mtime = mtime
            return self._proxy_cred_token
        except Exception:
            return ""

    def get_active_account_id(self) -> str:
        with self._lock:
            # 1. 优先读取 meta 中显式设置的 active_account_id
            aid = str(self.get_setting("active_account_id", "") or "").strip()
            if aid:
                for p in PROVIDERS:
                    for a in self._accounts[p]:
                        if a.id == aid:
                            return a.id

            # 2. 回退匹配本地凭据 ~/.zcode-proxy/credentials.json（带 mtime 缓存）
            curr_token = self._read_proxy_active_token_cached()
            if curr_token:
                for p in PROVIDERS:
                    for a in self._accounts[p]:
                        if a.secret == curr_token or a.jwt_token == curr_token or a.api_key == curr_token:
                            return a.id

            # 3. 兜底回退：第一个健康可用账号
            now = time.time()
            for p in PROVIDERS:
                for a in self._accounts[p]:
                    if a.is_selectable(now):
                        return a.id

            # 4. 任意第一个账号
            for p in PROVIDERS:
                if self._accounts[p]:
                    return self._accounts[p][0].id
            return ""

    def set_active_account(self, target_id: str, switched_out_reason: str = "") -> None:
        with self._lock:
            old_id = self.get_active_account_id()
            now = time.time()
            if old_id and old_id != target_id:
                old_acc = self._find_any_locked(old_id)
                if old_acc:
                    if switched_out_reason:
                        old_acc.last_switch_reason = switched_out_reason
                    old_acc.last_switched_at = now
                    old_acc.is_current = False
                    self._persist_account(old_acc)

            self.set_setting("active_account_id", target_id)
            target_acc = self._find_any_locked(target_id)
            if target_acc:
                target_acc.is_current = True
                self._persist_account(target_acc)

    def record_switch_reason(self, account_id: str, reason: str) -> None:
        with self._lock:
            acc = self._find_any_locked(account_id)
            if acc:
                acc.last_switch_reason = reason
                acc.last_switched_at = time.time()
                self._persist_account(acc)

    # ── 账号读取 ─────────────────────────────────────────────────────────────
    def list_accounts(self, provider: str | None = None) -> list[Account]:
        with self._lock:
            active_id = self.get_active_account_id()
            for p in PROVIDERS:
                for a in self._accounts[p]:
                    a.is_current = (a.id == active_id)
            if provider:
                return list(self._accounts.get(provider, []))
            return [a for p in PROVIDERS for a in self._accounts[p]]

    def list_groups(self) -> list[str]:
        with self._lock:
            groups = {"default"}
            for p in PROVIDERS:
                for a in self._accounts[p]:
                    if a.group_name:
                        groups.add(a.group_name)
            return sorted(groups)

    def find(self, provider: str, id_or_name: str) -> Account | None:
        with self._lock:
            acc = self._find_locked(provider, id_or_name)
            if acc:
                acc.is_current = (acc.id == self.get_active_account_id())
            return acc

    def find_any(self, id_or_name: str) -> Account | None:
        with self._lock:
            acc = self._find_any_locked(id_or_name)
            if acc:
                acc.is_current = (acc.id == self.get_active_account_id())
            return acc

    def _find_any_locked(self, id_or_name: str) -> Account | None:
        for p in PROVIDERS:
            for a in self._accounts[p]:
                if a.id == id_or_name or a.name == id_or_name:
                    return a
        return None

    def _find_locked(self, provider: str, id_or_name: str) -> Account | None:
        for a in self._accounts.get(provider, []):
            if a.id == id_or_name or a.name == id_or_name:
                return a
        return None

    # ── 账号增删改 ───────────────────────────────────────────────────────────
    def add_account(
        self,
        provider: str,
        name: str,
        secret: str,
        group_name: str = "default",
        proxy_url: str = "",
    ) -> Account:
        if provider not in PROVIDERS:
            raise ValueError(f"不支持的 provider: {provider}")
        account = Account.create(provider, name, secret, group_name=group_name, proxy_url=proxy_url)
        with self._lock:
            for a in self._accounts[provider]:
                if a.secret and a.secret == account.secret:
                    return a
            self._accounts[provider].append(account)
            self._persist_account(account)
        return account

    def remove_account(self, provider: str, id_or_name: str) -> bool:
        with self._lock:
            items = self._accounts.get(provider, [])
            target = next((a for a in items if a.id == id_or_name or a.name == id_or_name), None)
            if not target:
                return False
            self._accounts[provider] = [a for a in items if a.id != target.id]
            self._delete_account(target.id)
            return True

    def update_account(self, account: Account) -> None:
        with self._lock:
            account.ensure_device_mid()
            self._persist_account(account)

    def set_enabled(self, provider: str, id_or_name: str, enabled: bool) -> bool:
        with self._lock:
            account = self._find_locked(provider, id_or_name)
            if not account:
                return False
            account.enabled = enabled
            if not enabled:
                account.status = Status.DISABLED
            elif account.status == Status.DISABLED:
                account.status = Status.ACTIVE
            self._persist_account(account)
            return True

    # ── 智能负载均衡选择（支持 5 种策略 + 分组过滤 + 模型感知）─────────────────
    def _remaining_tokens(self, acc: Account, model: str = "") -> int:
        if acc.mode == "apiKey":
            return 999_999_999_999
        q = acc.quota or {}
        if not isinstance(q, dict) or not q:
            return 0
        if model:
            norm_m = model.upper()
            for k, v in q.items():
                if isinstance(v, dict) and (k.upper() == norm_m or norm_m in k.upper()):
                    rem = v.get("remaining")
                    if rem == -1:
                        return 999_999_999_999
                    return int(rem or 0)
        tot = 0
        for v in q.values():
            if isinstance(v, dict):
                rem = v.get("remaining")
                if rem == -1:
                    return 999_999_999_999
                if rem and int(rem) > 0:
                    tot += int(rem)
        return tot

    def _earliest_expiry(self, acc: Account, model: str = "") -> float:
        q = acc.quota or {}
        best = float("inf")
        norm_m = model.upper() if model else ""
        for k, v in q.items():
            if not isinstance(v, dict):
                continue
            if norm_m and not (k.upper() == norm_m or norm_m in k.upper()):
                continue
            rem = v.get("remaining")
            if rem is not None and int(rem or 0) <= 0 and rem != -1:
                continue
            exp = v.get("expires_at")
            if exp:
                try:
                    ts = float(exp)
                    ts = ts / 1000.0 if ts > 1e12 else ts
                    if ts > 0:
                        best = min(best, ts)
                except (TypeError, ValueError):
                    pass
        if best == float("inf") and isinstance(acc.plan, dict) and acc.plan.get("ends_at"):
            try:
                ts = float(acc.plan["ends_at"])
                best = ts / 1000.0 if ts > 1e12 else ts
            except (TypeError, ValueError):
                pass
        return best

    def select(
        self,
        provider: str,
        skip_ids: set[str] | None = None,
        model: str = "",
        allowed_groups: list[str] | None = None,
        session_key: str = "",
        strategy: str | None = None,
    ) -> Account | None:
        """按所选调度策略选择下一个健康可用账号。"""
        skip_ids = skip_ids or set()
        now = time.time()
        strat = strategy or self.lb_strategy()
        group_set = {g.strip() for g in (allowed_groups or []) if g and g.strip()}

        with self._lock:
            pool = [
                a for a in self._accounts.get(provider, [])
                if a.is_selectable(now)
                and a.id not in skip_ids
                and (not group_set or (a.group_name or "default") in group_set)
            ]
            if not pool:
                return None

            has_quota = [a for a in pool if self._remaining_tokens(a, model) > 0]
            candidates = has_quota if has_quota else pool

            if strat == "least_inflight":
                candidates.sort(key=lambda a: (a.inflight, -self._remaining_tokens(a, model)))
                return candidates[0]

            if strat == "expire_first":
                candidates.sort(key=lambda a: (self._earliest_expiry(a, model), a.inflight, -self._remaining_tokens(a, model)))
                return candidates[0]

            if strat == "weighted_quota":
                weights = [max(1, min(self._remaining_tokens(a, model), 10_000_000_000)) for a in candidates]
                return random.choices(candidates, weights=weights, k=1)[0]

            if strat == "sticky" and session_key:
                digest = int(hashlib.sha256(session_key.encode("utf-8", "ignore")).hexdigest()[:8], 16)
                return candidates[digest % len(candidates)]

            # 默认 round_robin
            idx = self._rotation.get(provider, 0) % len(candidates)
            account = candidates[idx]
            self._rotation[provider] = (idx + 1) % len(candidates)
            return account

    # ── 多租户子 API Key 管理 ────────────────────────────────────────────────
    def list_api_keys(self, reveal: bool = False) -> list[dict]:
        with self._lock:
            return [k.public_view(reveal_key=reveal) for k in self._api_keys.values()]

    def find_api_key(self, key_id: str) -> ApiKeyItem | None:
        with self._lock:
            return self._api_keys.get(key_id)

    def find_api_key_by_secret(self, secret: str) -> ApiKeyItem | None:
        if not secret:
            return None
        with self._lock:
            for item in self._api_keys.values():
                if secrets.compare_digest(item.key, secret):
                    return item
            return None

    def create_api_key(
        self,
        name: str,
        key: str | None = None,
        allowed_models: list[str] | None = None,
        allowed_groups: list[str] | None = None,
        rpm_limit: int = 0,
        max_tokens: int = 0,
        expires_at: float | None = None,
        note: str = "",
    ) -> ApiKeyItem:
        item = ApiKeyItem.create(
            name=name,
            key=key,
            allowed_models=allowed_models,
            allowed_groups=allowed_groups,
            rpm_limit=rpm_limit,
            max_tokens=max_tokens,
            expires_at=expires_at,
            note=note,
        )
        with self._lock:
            self._api_keys[item.id] = item
            self._persist_api_key(item)
        return item

    def update_api_key(self, key_id: str, patch: dict) -> ApiKeyItem | None:
        with self._lock:
            item = self._api_keys.get(key_id)
            if not item:
                return None
            if "name" in patch and patch["name"]:
                item.name = str(patch["name"]).strip()
            if "enabled" in patch:
                item.enabled = bool(patch["enabled"])
            if "allowed_models" in patch and isinstance(patch["allowed_models"], list):
                item.allowed_models = [str(m).strip() for m in patch["allowed_models"] if m and str(m).strip()]
            if "allowed_groups" in patch and isinstance(patch["allowed_groups"], list):
                item.allowed_groups = [str(g).strip() for g in patch["allowed_groups"] if g and str(g).strip()]
            if "rpm_limit" in patch:
                item.rpm_limit = max(0, int(patch["rpm_limit"] or 0))
            if "max_tokens" in patch:
                item.max_tokens = max(0, int(patch["max_tokens"] or 0))
            if "expires_at" in patch:
                item.expires_at = float(patch["expires_at"]) if patch["expires_at"] else None
            if "note" in patch:
                item.note = str(patch["note"] or "").strip()
            if patch.get("reset_usage"):
                item.used_tokens = 0
                item.request_count = 0
            self._persist_api_key(item)
            return item

    def delete_api_key(self, key_id: str) -> bool:
        with self._lock:
            if key_id not in self._api_keys:
                return False
            del self._api_keys[key_id]
            conn = self._conn()
            conn.execute(f"DELETE FROM {_KEYS_TBL} WHERE id = ?", (key_id,))
            conn.commit()
            return True

    def record_api_key_usage(self, key_id: str, total_tokens: int) -> None:
        with self._lock:
            item = self._api_keys.get(key_id)
            if not item:
                return
            item.request_count += 1
            item.used_tokens += max(0, int(total_tokens or 0))
            item.last_used_at = time.time()
            self._persist_api_key(item)

    def _persist_api_key(self, item: ApiKeyItem) -> None:
        conn = self._conn()
        conn.execute(
            f"""INSERT OR REPLACE INTO {_KEYS_TBL}
                (id, key, name, enabled, created_at, data)
                VALUES (?,?,?,?,?,?)""",
            (
                item.id, item.key, item.name, 1 if item.enabled else 0,
                item.created_at, json.dumps(item.to_dict(), ensure_ascii=False),
            ),
        )
        conn.commit()

    # ── 调用审计日志（request_logs）──────────────────────────────────────────
    def insert_request_log(self, entry: dict[str, Any]) -> None:
        with self._lock:
            conn = self._conn()
            conn.execute(
                f"""INSERT INTO {_LOGS_TBL} (
                    ts, req_id, protocol, model, mapped_model, provider,
                    account_id, account_name, api_key_id, api_key_name,
                    status_code, stream, input_tokens, output_tokens,
                    ttft_ms, duration_ms, tps, switched_count, error
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    float(entry.get("ts") or time.time()),
                    str(entry.get("req_id") or ""),
                    str(entry.get("protocol") or "openai"),
                    str(entry.get("model") or ""),
                    str(entry.get("mapped_model") or ""),
                    str(entry.get("provider") or ""),
                    str(entry.get("account_id") or ""),
                    str(entry.get("account_name") or ""),
                    str(entry.get("api_key_id") or ""),
                    str(entry.get("api_key_name") or ""),
                    int(entry.get("status_code") or 200),
                    1 if entry.get("stream") else 0,
                    int(entry.get("input_tokens") or 0),
                    int(entry.get("output_tokens") or 0),
                    int(entry.get("ttft_ms") or 0),
                    int(entry.get("duration_ms") or 0),
                    float(entry.get("tps") or 0.0),
                    int(entry.get("switched_count") or 0),
                    str(entry.get("error") or "")[:500],
                ),
            )
            # 定期裁剪避免无限增长
            max_rows = settings.REQUEST_LOG_MAX_ROWS
            if max_rows > 0:
                conn.execute(
                    f"""DELETE FROM {_LOGS_TBL}
                        WHERE id NOT IN (
                            SELECT id FROM {_LOGS_TBL} ORDER BY id DESC LIMIT ?
                        )""",
                    (max_rows,),
                )
            conn.commit()

    def list_request_logs(self, limit: int = 100, status_filter: str = "") -> list[dict]:
        limit = max(1, min(500, int(limit or 100)))
        with self._lock:
            conn = self._conn()
            if status_filter == "error":
                rows = conn.execute(
                    f"SELECT * FROM {_LOGS_TBL} WHERE status_code >= 400 ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            elif status_filter == "ok":
                rows = conn.execute(
                    f"SELECT * FROM {_LOGS_TBL} WHERE status_code < 400 ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM {_LOGS_TBL} ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_dashboard_metrics(self, hours: int = 24) -> dict[str, Any]:
        since = time.time() - max(1, int(hours)) * 3600
        with self._lock:
            conn = self._conn()
            summary_row = conn.execute(
                f"""SELECT
                    COUNT(*) AS total_requests,
                    SUM(CASE WHEN status_code < 400 THEN 1 ELSE 0 END) AS ok_requests,
                    SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS err_requests,
                    COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                    COALESCE(AVG(CASE WHEN ttft_ms > 0 THEN ttft_ms END), 0) AS avg_ttft_ms,
                    COALESCE(AVG(CASE WHEN tps > 0 THEN tps END), 0) AS avg_tps,
                    COALESCE(SUM(switched_count), 0) AS total_switches
                FROM {_LOGS_TBL} WHERE ts >= ?""",
                (since,),
            ).fetchone()

            by_model_rows = conn.execute(
                f"""SELECT
                    COALESCE(NULLIF(mapped_model, ''), model) AS model,
                    COUNT(*) AS requests,
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,
                    SUM(CASE WHEN status_code < 400 THEN 1 ELSE 0 END) AS ok_requests
                FROM {_LOGS_TBL} WHERE ts >= ?
                GROUP BY 1 ORDER BY requests DESC LIMIT 12""",
                (since,),
            ).fetchall()

            by_account_rows = conn.execute(
                f"""SELECT
                    COALESCE(NULLIF(account_name, ''), account_id, 'unknown') AS account,
                    COUNT(*) AS requests,
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens,
                    SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS errors
                FROM {_LOGS_TBL} WHERE ts >= ?
                GROUP BY 1 ORDER BY requests DESC LIMIT 12""",
                (since,),
            ).fetchall()

            # 按小时趋势（最近 24 小时桶）
            hourly_rows = conn.execute(
                f"""SELECT
                    CAST(ts / 3600 AS INTEGER) * 3600 AS bucket_ts,
                    COUNT(*) AS requests,
                    SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS errors,
                    COALESCE(SUM(input_tokens + output_tokens), 0) AS tokens
                FROM {_LOGS_TBL} WHERE ts >= ?
                GROUP BY 1 ORDER BY 1 ASC""",
                (since,),
            ).fetchall()

            s = dict(summary_row) if summary_row else {}
            total_req = int(s.get("total_requests") or 0)
            ok_req = int(s.get("ok_requests") or 0)
            return {
                "hours": hours,
                "summary": {
                    "total_requests": total_req,
                    "ok_requests": ok_req,
                    "err_requests": int(s.get("err_requests") or 0),
                    "success_rate": round(ok_req * 100.0 / total_req, 2) if total_req > 0 else 100.0,
                    "total_input_tokens": int(s.get("total_input_tokens") or 0),
                    "total_output_tokens": int(s.get("total_output_tokens") or 0),
                    "total_tokens": int(s.get("total_input_tokens") or 0) + int(s.get("total_output_tokens") or 0),
                    "avg_ttft_ms": round(float(s.get("avg_ttft_ms") or 0), 1),
                    "avg_tps": round(float(s.get("avg_tps") or 0), 1),
                    "total_switches": int(s.get("total_switches") or 0),
                },
                "by_model": [dict(r) for r in by_model_rows],
                "by_account": [dict(r) for r in by_account_rows],
                "hourly": [dict(r) for r in hourly_rows],
            }

    def clear_request_logs(self) -> int:
        with self._lock:
            conn = self._conn()
            cur = conn.execute(f"DELETE FROM {_LOGS_TBL}")
            conn.commit()
            return cur.rowcount

    # ── 导入 / 导出 ─────────────────────────────────────────────────────────
    def export(self) -> dict:
        with self._lock:
            return {
                "version": 2,
                "exported_at": time.time(),
                "providers": {
                    p: [
                        {
                            "name": a.name,
                            "mode": a.mode,
                            "secret": a.secret,
                            "group_name": a.group_name,
                            "proxy_url": a.proxy_url,
                        }
                        for a in self._accounts[p]
                    ]
                    for p in PROVIDERS
                },
            }

    def import_accounts(self, payload: dict) -> int:
        providers = payload.get("providers", {})
        count = 0
        for provider, items in providers.items():
            if provider not in PROVIDERS or not isinstance(items, list):
                continue
            for it in items:
                secret = it.get("secret") or it.get("token") or it.get("jwtToken") or it.get("apiKey")
                if not secret:
                    continue
                self.add_account(
                    provider,
                    it.get("name", provider),
                    secret,
                    group_name=it.get("group_name", "default"),
                    proxy_url=it.get("proxy_url", ""),
                )
                count += 1
        return count


# 单例
store = Store()
