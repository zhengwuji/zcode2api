"""多渠道运维告警通知器（Webhook / 飞书 / 钉钉 / 企业微信 / Telegram / Bark）。

带内存防抖窗口（默认 5 分钟内同类事件不重复刷屏），支持后台一键测试推送。
"""

from __future__ import annotations

import asyncio
import time
import urllib.parse
from typing import Any

from . import logs
from .http_client import http_pool
from .store import store


class Notifier:
    def __init__(self, dedup_seconds: int = 300) -> None:
        self._dedup_seconds = dedup_seconds
        self._last_sent: dict[str, float] = {}

    def _build_payload(self, target_type: str, event: str, title: str, message: str) -> tuple[str, dict | None, str]:
        """返回 (HTTP method, json_body_or_none, extra_url_suffix)。"""
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
        full_text = f"[zcode2api · {event}]\n{title}\n{message}\n时间: {ts_str}"
        t = (target_type or "generic").lower()

        if t == "feishu":
            return "POST", {"msg_type": "text", "content": {"text": full_text}}, ""
        if t == "dingtalk":
            return "POST", {"msgtype": "text", "text": {"content": full_text}}, ""
        if t == "wecom":
            return "POST", {"msgtype": "text", "text": {"content": full_text}}, ""
        if t == "telegram":
            return "POST", {"text": full_text}, ""
        if t == "bark":
            enc_title = urllib.parse.quote(f"zcode2api: {title}", safe="")
            enc_body = urllib.parse.quote(message, safe="")
            return "GET", None, f"/{enc_title}/{enc_body}"

        # generic JSON webhook
        return "POST", {
            "source": "zcode2api",
            "event": event,
            "title": title,
            "message": message,
            "timestamp": int(time.time()),
        }, ""

    async def _send_one(self, target: dict[str, Any], event: str, title: str, message: str) -> dict[str, Any]:
        url = str(target.get("url") or "").strip()
        if not url:
            return {"ok": False, "name": target.get("name", ""), "error": "URL 为空"}
        t_type = str(target.get("type") or "generic").lower()
        method, payload, suffix = self._build_payload(t_type, event, title, message)
        final_url = url.rstrip("/") + suffix if suffix else url
        client = http_pool.get_client(store.global_proxy())
        try:
            if method == "GET":
                res = await client.get(final_url, timeout=10.0)
            else:
                res = await client.post(final_url, json=payload, timeout=10.0)
            ok = 200 <= res.status_code < 300
            return {
                "ok": ok,
                "name": target.get("name") or t_type,
                "status": res.status_code,
                "error": "" if ok else res.text[:200],
            }
        except Exception as err:
            return {"ok": False, "name": target.get("name") or t_type, "error": str(err)}

    async def emit(self, event: str, title: str, message: str, force: bool = False) -> list[dict[str, Any]]:
        cfg = store.webhook_config()
        if not force:
            if not cfg.get("enabled"):
                return []
            if event not in (cfg.get("events") or []):
                return []
            dedup_key = f"{event}:{title}"
            now = time.time()
            if now - self._last_sent.get(dedup_key, 0.0) < self._dedup_seconds:
                return []
            self._last_sent[dedup_key] = now

        targets = [t for t in (cfg.get("targets") or []) if t.get("enabled", True) and t.get("url")]
        if not targets:
            return []

        results = await asyncio.gather(
            *[self._send_one(t, event, title, message) for t in targets],
            return_exceptions=False,
        )
        for r in results:
            if not r.get("ok"):
                logs.warn("notifier", f"Webhook 推送失败 ({r.get('name')}): {r.get('error')}")
        return results


notifier = Notifier()
