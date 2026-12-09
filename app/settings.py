"""运行期配置：环境变量 + 默认值。

所有可调参数集中在此。账号与凭证不在此处，而是持久化到 data/ 目录（见 store.py）。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# 项目根目录
ROOT_DIR = Path(__file__).resolve().parents[1]


def _resolve_path(env_name: str, default: str) -> Path:
    raw = (os.getenv(env_name, default) or default).strip()
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def _int(env_name: str, default: int) -> int:
    try:
        return int(os.getenv(env_name, str(default)))
    except (TypeError, ValueError):
        return default


# ── 目录 ─────────────────────────────────────────────────────────────────────
DATA_DIR = _resolve_path("ZCODE_DATA_DIR", "data")
# 账号与设置持久化到本地 SQLite
DB_PATH = DATA_DIR / "accounts.db"
STATIC_DIR = Path(__file__).resolve().parent / "statics"

# ── 服务 ─────────────────────────────────────────────────────────────────────
PORT = _int("ZCODE_PORT", 3335)
HOST = os.getenv("ZCODE_HOST", "0.0.0.0")
CORS_ORIGINS = [
    o.strip() for o in os.getenv("ZCODE_CORS_ORIGINS", "*").split(",") if o.strip()
]

# ── 鉴权与安全 ───────────────────────────────────────────────────────────────
# 后台管理密码默认值，首次启动写入 data/accounts.db，之后以数据库（meta 表）为准。
DEFAULT_ADMIN_KEY = os.getenv("ZCODE_ADMIN_KEY", "zcode")
ADMIN_LOGIN_MAX_ATTEMPTS = _int("ZCODE_ADMIN_LOGIN_MAX_ATTEMPTS", 10)
ADMIN_LOGIN_WINDOW = _int("ZCODE_ADMIN_LOGIN_WINDOW", 300)  # 秒

# ── 验证码缓存与常驻 Worker ──────────────────────────────────────────────────
CAPTCHA_CACHE_TTL = _int("CAPTCHA_CACHE_TTL", 45_000)                # ms
CAPTCHA_PREWARM_MARGIN = _int("CAPTCHA_PREWARM_MARGIN", 10_000)      # ms，提前预热窗口
CAPTCHA_CONFIG_CACHE_TTL = _int("CAPTCHA_CONFIG_CACHE_TTL", 600_000)  # ms

# 验证码求解（无浏览器：常驻 Node + jsdom Worker，故障回退单次 solver.js）
NODE_PATH = os.getenv("ZCODE_NODE_PATH", "node")
CAPTCHA_SOLVER_DIR = ROOT_DIR / "captcha_node"
CAPTCHA_WORKER_JS = CAPTCHA_SOLVER_DIR / "worker.js"
CAPTCHA_SOLVER_JS = CAPTCHA_SOLVER_DIR / "solver.js"
CAPTCHA_SOLVE_RETRIES = _int("ZCODE_CAPTCHA_RETRIES", 4)
CAPTCHA_SOLVE_TIMEOUT = _int("ZCODE_CAPTCHA_TIMEOUT", 40)  # 每次求解超时（秒）
CAPTCHA_PREWARM_ENABLED = os.getenv("ZCODE_CAPTCHA_PREWARM", "true").lower() in ("true", "1", "yes")

# ── 用量监控与退避冷却 ───────────────────────────────────────────────────────
# 后台自动刷新账号额度的间隔（秒）。0 表示关闭后台轮询，仅按需刷新。
QUOTA_REFRESH_INTERVAL = _int("ZCODE_QUOTA_REFRESH_INTERVAL", 60)
# 限流（cooling）基础冷却时长（秒），用于指数退避起点
COOLING_SECONDS = _int("ZCODE_COOLING_SECONDS", 60)
COOLING_MAX_SECONDS = _int("ZCODE_COOLING_MAX_SECONDS", 1800)
# 同一账号额度刷新防抖间隔（秒）
QUOTA_DEBOUNCE_SECONDS = _int("ZCODE_QUOTA_DEBOUNCE_SECONDS", 8)
# 审计日志保留条数上限
REQUEST_LOG_MAX_ROWS = _int("ZCODE_REQUEST_LOG_MAX_ROWS", 5000)

# ── 上游代理与端点 ───────────────────────────────────────────────────────────
GLOBAL_PROXY_URL = os.getenv("ZCODE_PROXY_URL", "").strip()

UPSTREAM = {
    "zai": os.getenv(
        "ZAI_UPSTREAM_URL",
        "https://zcode.z.ai/api/v1/zcode-plan/anthropic/v1/messages",
    ),
    "zai_fallback": os.getenv(
        "ZAI_FALLBACK_URL",
        "https://api.z.ai/api/anthropic/v1/messages",
    ),
    "bigmodel": os.getenv(
        "BIGMODEL_UPSTREAM_URL",
        "https://open.bigmodel.cn/api/anthropic/v1/messages",
    ),
}

# ZCode 计费 / 额度查询端点
ZCODE_BILLING_BASE = "https://zcode.z.ai/api/v1/zcode-plan"

USER_AGENT = os.getenv("UPSTREAM_USER_AGENT", "ZCode/3.14.0")
APP_VERSION = "2.4.0"
