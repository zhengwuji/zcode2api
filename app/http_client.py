"""共享异步 HTTP 连接池管理器。

统一复用 TCP/TLS 长连接（支持 HTTP/2 与单账号/全局 HTTP/SOCKS5 代理隔离），
避免每次请求重复建连和 TLS 握手，显著降低 TTFT。
"""

from __future__ import annotations

import asyncio
from typing import Dict

import httpx

from . import settings


class HttpPool:
    def __init__(self) -> None:
        self._clients: Dict[str, httpx.AsyncClient] = {}
        self._lock = asyncio.Lock()

    def _build_client(self, proxy_url: str | None) -> httpx.AsyncClient:
        limits = httpx.Limits(
            max_connections=100,
            max_keepalive_connections=40,
            keepalive_expiry=60.0,
        )
        timeout = httpx.Timeout(connect=25.0, read=None, write=120.0, pool=30.0)
        kwargs: dict = {
            "timeout": timeout,
            "limits": limits,
            "follow_redirects": True,
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        try:
            return httpx.AsyncClient(http2=True, **kwargs)
        except Exception:
            return httpx.AsyncClient(http2=False, **kwargs)

    def get_client(self, proxy_url: str | None = None) -> httpx.AsyncClient:
        """获取对应代理配置的共享 AsyncClient（空字符串表示直连或全局代理）。"""
        effective = (proxy_url or "").strip() or settings.GLOBAL_PROXY_URL
        key = effective or "__direct__"
        client = self._clients.get(key)
        if client is None or client.is_closed:
            client = self._build_client(effective or None)
            self._clients[key] = client
        return client

    def resolve_proxy(self, account_proxy: str | None = None, store_global_proxy: str | None = None) -> str:
        """优先级：账号独立代理 > 后台全局代理设置 > 环境变量 ZCODE_PROXY_URL。"""
        for cand in (account_proxy, store_global_proxy, settings.GLOBAL_PROXY_URL):
            if cand and cand.strip():
                return cand.strip()
        return ""

    async def close_all(self) -> None:
        async with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            try:
                if not c.is_closed:
                    await c.aclose()
            except Exception:
                pass


http_pool = HttpPool()
