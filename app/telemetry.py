"""可观测性中心：实时请求日志 SSE 广播、内存指标计数器、/healthz 与 Prometheus /metrics。"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Any

from . import settings
from .captcha import captcha_manager
from .store import store


class TelemetryHub:
    def __init__(self, max_recent: int = 200) -> None:
        self._started_at = time.time()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max_recent)
        self._subscribers: set[asyncio.Queue] = set()

        # 进程期累计指标（供 Prometheus /metrics）
        self.total_requests: int = 0
        self.ok_requests: int = 0
        self.error_requests: int = 0
        self.active_requests: int = 0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.total_switches: int = 0
        self.requests_by_protocol: dict[str, int] = {"openai": 0, "anthropic": 0, "responses": 0}
        self.requests_by_model: dict[str, int] = {}

    def on_request_start(self, protocol: str) -> None:
        self.active_requests += 1
        self.total_requests += 1
        self.requests_by_protocol[protocol] = self.requests_by_protocol.get(protocol, 0) + 1

    def on_request_end(self, entry: dict[str, Any]) -> None:
        self.active_requests = max(0, self.active_requests - 1)
        status_code = int(entry.get("status_code") or 200)
        if status_code < 400:
            self.ok_requests += 1
        else:
            self.error_requests += 1

        in_tok = int(entry.get("input_tokens") or 0)
        out_tok = int(entry.get("output_tokens") or 0)
        self.total_input_tokens += in_tok
        self.total_output_tokens += out_tok
        self.total_switches += int(entry.get("switched_count") or 0)

        model = str(entry.get("mapped_model") or entry.get("model") or "unknown")
        self.requests_by_model[model] = self.requests_by_model.get(model, 0) + 1

        self._recent.appendleft(entry)

        try:
            store.insert_request_log(entry)
        except Exception:
            pass

        # 推送到所有实时日志订阅者
        dead: list[asyncio.Queue] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(entry)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(entry)
                except Exception:
                    dead.append(q)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def recent_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._recent)[:limit]

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def health_snapshot(self) -> dict[str, Any]:
        accounts = store.list_accounts()
        now = time.time()
        selectable = sum(1 for a in accounts if a.is_selectable(now))
        return {
            "status": "ok",
            "version": settings.APP_VERSION,
            "uptime_seconds": int(now - self._started_at),
            "accounts": {
                "total": len(accounts),
                "selectable": selectable,
                "active_id": store.get_active_account_id(),
            },
            "lb_strategy": store.lb_strategy(),
            "active_requests": self.active_requests,
            "total_requests": self.total_requests,
            "captcha": captcha_manager.status_snapshot(),
        }

    def render_prometheus(self) -> str:
        """渲染标准 Prometheus text/plain 0.0.4 指标。"""
        accounts = store.list_accounts()
        now = time.time()
        selectable = sum(1 for a in accounts if a.is_selectable(now))
        cap = captcha_manager.status_snapshot()

        lines = [
            "# HELP zcode2api_uptime_seconds Process uptime in seconds",
            "# TYPE zcode2api_uptime_seconds gauge",
            f"zcode2api_uptime_seconds {int(now - self._started_at)}",
            "# HELP zcode2api_active_requests Current in-flight gateway requests",
            "# TYPE zcode2api_active_requests gauge",
            f"zcode2api_active_requests {self.active_requests}",
            "# HELP zcode2api_requests_total Total gateway requests",
            "# TYPE zcode2api_requests_total counter",
            f'zcode2api_requests_total{{outcome="ok"}} {self.ok_requests}',
            f'zcode2api_requests_total{{outcome="error"}} {self.error_requests}',
            "# HELP zcode2api_tokens_total Total tokens processed",
            "# TYPE zcode2api_tokens_total counter",
            f'zcode2api_tokens_total{{direction="input"}} {self.total_input_tokens}',
            f'zcode2api_tokens_total{{direction="output"}} {self.total_output_tokens}',
            "# HELP zcode2api_account_switches_total Total automatic account failover switches",
            "# TYPE zcode2api_account_switches_total counter",
            f"zcode2api_account_switches_total {self.total_switches}",
            "# HELP zcode2api_accounts_count Accounts by availability",
            "# TYPE zcode2api_accounts_count gauge",
            f'zcode2api_accounts_count{{state="total"}} {len(accounts)}',
            f'zcode2api_accounts_count{{state="selectable"}} {selectable}',
            "# HELP zcode2api_captcha_solves_total Captcha solver statistics",
            "# TYPE zcode2api_captcha_solves_total counter",
            f'zcode2api_captcha_solves_total{{result="ok"}} {cap["solve_count"]}',
            f'zcode2api_captcha_solves_total{{result="fail"}} {cap["fail_count"]}',
        ]
        for proto, cnt in self.requests_by_protocol.items():
            lines.append(f'zcode2api_requests_by_protocol_total{{protocol="{proto}"}} {cnt}')
        for model, cnt in self.requests_by_model.items():
            safe_m = model.replace('"', "")
            lines.append(f'zcode2api_requests_by_model_total{{model="{safe_m}"}} {cnt}')
        return "\n".join(lines) + "\n"


telemetry = TelemetryHub()
