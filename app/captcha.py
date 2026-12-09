"""验证码求解管理器（无浏览器 · 常驻 Node Worker + 后台提前预热）。

特性：
- 常驻 Node + jsdom Worker 进程，内存复用阿里云 SDK 脚本，避免冷启动开销；
- 后台预热任务在缓存过期前提前异步刷新，业务请求零等待；
- 支持 force_fresh=True 强制获取全新 verifyParam（用于套餐领取等一次性场景）；
- Worker 异常时自动重启，必要时平滑降级为单次 solver.js 子进程。
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time

import httpx

from . import logs, settings
from .http_client import http_pool


class CaptchaManager:
    def __init__(self) -> None:
        self._cached: str | None = None
        self._cached_at: float = 0.0
        self._lock = asyncio.Lock()
        self._worker_lock = asyncio.Lock()
        self._config_cache: dict | None = None
        self._config_cache_at: float = 0.0

        self._proc: asyncio.subprocess.Process | None = None
        self._prewarm_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

        # 运行指标
        self.solve_count: int = 0
        self.fail_count: int = 0
        self.last_solve_ms: int = 0
        self.worker_mode: str = "idle"  # "worker" | "subprocess" | "idle"

    # ── 配置 ─────────────────────────────────────────────────────────────────
    async def fetch_config(self) -> dict:
        now = time.time() * 1000
        if self._config_cache and now - self._config_cache_at < settings.CAPTCHA_CONFIG_CACHE_TTL:
            return self._config_cache
        try:
            client = http_pool.get_client()
            res = await client.get("https://zcode.z.ai/api/v1/client/configs", timeout=15.0)
            res.raise_for_status()
            captcha = ((res.json().get("data") or {}).get("configs") or {}).get("captcha")
            if captcha:
                self._config_cache = captcha
                self._config_cache_at = now
                return captcha
        except (httpx.HTTPError, ValueError) as err:
            logs.warn("captcha", f"获取配置失败，使用默认: {err}")
        return {"enabled": True, "prefix": "no8xfe", "region": "sgp", "sceneId": "11xygtvd"}

    # ── 公共求解接口 ─────────────────────────────────────────────────────────
    async def get_verify_param(self, port: int | None = None, force_fresh: bool = False) -> str:
        now = time.time() * 1000
        if not force_fresh and self._cached and now - self._cached_at < settings.CAPTCHA_CACHE_TTL:
            return self._cached

        async with self._lock:
            now = time.time() * 1000
            if not force_fresh and self._cached and now - self._cached_at < settings.CAPTCHA_CACHE_TTL:
                return self._cached

            config = await self.fetch_config()
            param = await self._solve(config)
            self._cached = param
            self._cached_at = time.time() * 1000
            return param

    async def solve(self, force_fresh: bool = True) -> str:
        """兼容方法：默认获取全新 verifyParam（供套餐领取等一次性校验使用）。"""
        return await self.get_verify_param(force_fresh=force_fresh)

    # ── 常驻 Worker 管理 ─────────────────────────────────────────────────────
    async def _ensure_worker(self) -> asyncio.subprocess.Process | None:
        if not settings.CAPTCHA_WORKER_JS.exists():
            return None
        if self._proc is not None and self._proc.returncode is None:
            return self._proc

        try:
            proc = await asyncio.create_subprocess_exec(
                settings.NODE_PATH,
                str(settings.CAPTCHA_WORKER_JS),
                cwd=str(settings.CAPTCHA_SOLVER_DIR),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            info = json.loads(raw.decode("utf-8", "ignore") or "{}")
            if info.get("ready"):
                self._proc = proc
                self.worker_mode = "worker"
                return proc
            proc.kill()
        except Exception as err:
            logs.warn("captcha", f"常驻 Worker 启动失败，将回退单次求解模式: {err}")
        return None

    async def _kill_worker(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

    async def _solve_via_worker(self, scene: str, region: str, prefix: str) -> str | None:
        async with self._worker_lock:
            proc = await self._ensure_worker()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return None

            req_id = secrets.token_hex(6)
            payload = json.dumps({
                "id": req_id,
                "cmd": "solve",
                "scene": scene,
                "region": region,
                "prefix": prefix,
            }) + "\n"

            try:
                proc.stdin.write(payload.encode("utf-8"))
                await proc.stdin.drain()
                line = await asyncio.wait_for(
                    proc.stdout.readline(),
                    timeout=settings.CAPTCHA_SOLVE_TIMEOUT,
                )
                if not line:
                    await self._kill_worker()
                    return None
                resp = json.loads(line.decode("utf-8", "ignore"))
                if resp.get("ok") and resp.get("param"):
                    self.last_solve_ms = int(resp.get("ms") or 0)
                    return str(resp["param"]).strip()
                return None
            except asyncio.TimeoutError:
                await self._kill_worker()
                return None
            except Exception:
                await self._kill_worker()
                return None

    async def _solve(self, config: dict) -> str:
        scene = config.get("sceneId") or "11xygtvd"
        region = config.get("region") or "sgp"
        prefix = config.get("prefix") or "no8xfe"

        last_err: str | None = None
        for attempt in range(1, settings.CAPTCHA_SOLVE_RETRIES + 1):
            t0 = time.time()
            param: str | None = None
            try:
                # 优先使用常驻 Worker
                param = await self._solve_via_worker(scene, region, prefix)
                if not param:
                    self.worker_mode = "subprocess"
                    param = await self._run_solver(scene, region, prefix)
                    if param:
                        self.last_solve_ms = int((time.time() - t0) * 1000)
            except Exception as err:  # noqa: BLE001
                last_err = str(err)
                param = None

            if param:
                self.solve_count += 1
                if attempt > 1:
                    logs.ok("captcha", f"求解成功（第 {attempt} 次尝试，{self.last_solve_ms}ms）")
                return param
            self.fail_count += 1
            logs.warn("captcha", f"第 {attempt}/{settings.CAPTCHA_SOLVE_RETRIES} 次求解未果，重试…")

        raise RuntimeError(f"验证码求解失败: {last_err or '多次重试无结果'}")

    async def _run_solver(self, scene: str, region: str, prefix: str) -> str | None:
        if not settings.CAPTCHA_SOLVER_JS.exists():
            raise RuntimeError(
                f"未找到求解器 {settings.CAPTCHA_SOLVER_JS}，请先在 captcha_node 下执行 npm install"
            )
        proc = await asyncio.create_subprocess_exec(
            settings.NODE_PATH, str(settings.CAPTCHA_SOLVER_JS), scene, region, prefix,
            cwd=str(settings.CAPTCHA_SOLVER_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=settings.CAPTCHA_SOLVE_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return None
        except FileNotFoundError as err:
            raise RuntimeError(f"无法启动 Node（{settings.NODE_PATH}）: {err}") from err

        for line in stdout.decode("utf-8", "ignore").splitlines():
            if line.startswith("VERIFY_PARAM="):
                return line[len("VERIFY_PARAM="):].strip()
        return None

    # ── 后台预热器 ───────────────────────────────────────────────────────────
    def start_prewarmer(self) -> None:
        if not settings.CAPTCHA_PREWARM_ENABLED:
            return
        if self._prewarm_task is None:
            self._stop_event.clear()
            self._prewarm_task = asyncio.create_task(self._prewarm_loop())

    async def _prewarm_loop(self) -> None:
        # 延迟 3 秒启动，避免和 FastAPI 启动争抢
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

        # 仅预热 Worker 进程本身，仅在存在 zai JWT 账号时主动刷新缓存
        async with self._worker_lock:
            await self._ensure_worker()

        while not self._stop_event.is_set():
            try:
                from .store import store
                has_zai_jwt = any(
                    a.provider == "zai" and a.mode == "jwt" and a.is_selectable()
                    for a in store.list_accounts("zai")
                )
                if has_zai_jwt:
                    now_ms = time.time() * 1000
                    remain_ms = settings.CAPTCHA_CACHE_TTL - (now_ms - self._cached_at)
                    if not self._cached or remain_ms <= settings.CAPTCHA_PREWARM_MARGIN:
                        await self.get_verify_param(force_fresh=True)
            except Exception:
                pass

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    def status_snapshot(self) -> dict:
        now_ms = time.time() * 1000
        ttl_left_ms = max(0, int(settings.CAPTCHA_CACHE_TTL - (now_ms - self._cached_at))) if self._cached else 0
        worker_alive = self._proc is not None and self._proc.returncode is None
        return {
            "mode": self.worker_mode,
            "worker_alive": worker_alive,
            "cached": bool(self._cached and ttl_left_ms > 0),
            "cache_ttl_left_ms": ttl_left_ms,
            "solve_count": self.solve_count,
            "fail_count": self.fail_count,
            "last_solve_ms": self.last_solve_ms,
        }

    def invalidate(self) -> None:
        self._cached = None
        self._cached_at = 0.0

    async def close(self) -> None:
        self._stop_event.set()
        if self._prewarm_task is not None:
            self._prewarm_task.cancel()
            await asyncio.gather(self._prewarm_task, return_exceptions=True)
            self._prewarm_task = None
        await self._kill_worker()


captcha_manager = CaptchaManager()
