"""核心全协议反代网关：/v1/messages (Anthropic) · /v1/chat/completions (OpenAI) · /v1/responses (Responses API)。

核心特性：
- 多租户 API Key 鉴权、RPM 限速、模型白名单与账号分组隔离
- 自定义模型别名映射 + 全池耗尽自动模型降级链
- 5 种负载均衡策略（轮询 / 剩余额度加权 / 最少并发 / 会话粘性 / 临期优先）
- 指数退避冷却（识别 Retry-After）+ 共享异步 HTTP 连接池 + 单账号独立代理/指纹
- 实时 Token/TTFT/TPS 采集、SSE 日志广播与流结束后防抖刷新额度
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import urllib.parse
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import logs, settings
from ..agent import build_request
from ..auth_admin import GatewayAuthContext, verify_gateway_key
from ..captcha import captcha_manager
from ..http_client import http_pool
from ..models import Account, Status
from ..notifier import notifier
from ..openai_bridge import (
    anthropic_to_openai_response,
    anthropic_to_responses_response,
    estimate_tokens,
    openai_to_anthropic_body_async,
    responses_to_anthropic_body,
    stream_anthropic_to_openai,
    stream_anthropic_to_responses,
)
from ..quota import schedule_debounced_refresh
from ..store import store
from ..telemetry import telemetry

router = APIRouter()

MAX_CAPTCHA_RETRIES = 3
MAX_ACCOUNT_ATTEMPTS = 6

# 基础核心模型列表
BASE_MODELS = ["GLM-5.3", "GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"]

# 命中以下信号则认为账号额度用完或限流
_EXHAUST_KEYWORDS = ("quota", "insufficient", "balance", "exhaust", "额度", "余额不足")
_RATE_LIMIT_KEYWORDS = ("rate limit", "too many requests", "frequency limit", "并发超限", "请求过于频繁", "限流", "429")

_NEXT_ACCOUNT = object()


def _resolve_model_chain(raw_model: str) -> tuple[str | None, list[str]]:
    """解析可选 provider 前缀、应用自定义别名映射，并返回候选模型链（主模型 + 降级链）。"""
    provider_hint: str | None = None
    m = (raw_model or "GLM-5.3").strip()
    if "/" in m:
        prefix, rest = m.split("/", 1)
        if prefix.lower() in ("zai", "bigmodel"):
            provider_hint = prefix.lower()
            m = rest.strip()

    routes = store.model_routes()
    aliases: dict[str, str] = routes.get("aliases") or {}
    fallbacks: dict[str, list[str]] = routes.get("fallbacks") or {}

    primary = aliases.get(m.lower(), m)
    chain: list[str] = [primary]
    for fb in fallbacks.get(primary, []):
        mapped_fb = aliases.get(fb.lower(), fb)
        if mapped_fb not in chain:
            chain.append(mapped_fb)
    return provider_hint, chain


def _detect_provider(provider_hint: str | None, headers, allowed_groups: list[str]) -> str:
    if provider_hint in ("zai", "bigmodel"):
        return provider_hint
    h_prov = (headers.get("x-provider") or "").strip().lower()
    if h_prov in ("zai", "bigmodel"):
        return h_prov

    group_set = {g.strip() for g in (allowed_groups or []) if g and g.strip()}

    def _pool_of(p: str) -> list[Account]:
        return [
            a for a in store.list_accounts(p)
            if a.is_selectable() and (not group_set or (a.group_name or "default") in group_set)
        ]

    def _total_quota(p: str) -> int:
        total = 0
        for a in _pool_of(p):
            total += store._remaining_tokens(a)
        return total

    zai_quota = _total_quota("zai")
    bigmodel_quota = _total_quota("bigmodel")
    if bigmodel_quota > 0 and zai_quota <= 0:
        return "bigmodel"
    if zai_quota > 0 and bigmodel_quota <= 0:
        return "zai"

    zai_avail = bool(_pool_of("zai"))
    bm_avail = bool(_pool_of("bigmodel"))
    if not zai_avail and bm_avail:
        return "bigmodel"
    return "zai"


def _normalize_anthropic_messages(body: dict, target_model: str) -> dict:
    out = dict(body)
    out["model"] = target_model
    messages = out.get("messages")
    if isinstance(messages, list):
        bridged = []
        for msg in messages:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                bridged.append({**msg, "content": [{"type": "text", "text": msg["content"] or " "}]})
            else:
                bridged.append(msg)
        out["messages"] = bridged
    return out


def _compute_session_key(body: dict, headers) -> str:
    """为 sticky 会话粘性路由提取稳定会话键。"""
    for h in ("x-session-id", "x-conversation-id", "x-client-id"):
        v = headers.get(h)
        if v:
            return str(v)
    if body.get("user"):
        return str(body["user"])
    meta = body.get("metadata")
    if isinstance(meta, dict) and meta.get("user_id"):
        return str(meta["user_id"])
    # 回退：取 system + 第一条用户消息做稳定哈希，保证多轮对话命中同一账号提高 Prompt Cache
    seed_parts: list[str] = []
    if body.get("system"):
        seed_parts.append(str(body["system"])[:200])
    for msg in (body.get("messages") or [])[:2]:
        if isinstance(msg, dict):
            seed_parts.append(f"{msg.get('role')}:{str(msg.get('content'))[:160]}")
    raw = "|".join(seed_parts)
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()[:16] if raw else ""


def _parse_retry_after(resp: httpx.Response | None) -> int | None:
    if resp is None:
        return None
    val = resp.headers.get("retry-after")
    if not val:
        return None
    try:
        sec = int(float(val))
        return max(5, min(sec, settings.COOLING_MAX_SECONDS))
    except ValueError:
        return None


def _compute_backoff(account: Account, retry_after: int | None = None) -> int:
    if retry_after is not None:
        return retry_after
    n = max(1, account.consecutive_errors)
    base = max(10, settings.COOLING_SECONDS)
    return min(base * (2 ** min(n - 1, 5)), settings.COOLING_MAX_SECONDS)


def _is_captcha_error(text: str) -> bool:
    low = text.lower()
    return "captcha" in low or "verify token" in low or "verify failed" in low


def _is_exhausted(status_code: int, text: str) -> bool:
    if status_code in (402,):
        return True
    low = text.lower()
    return any(k in low for k in _EXHAUST_KEYWORDS)


def _check_business_error(data: dict | None, text: str) -> tuple[bool, str, str]:
    """检查响应中是否隐藏了业务报错信息。返回 (is_error, error_type, message)。"""
    low_text = text.lower()
    if any(k in low_text for k in _RATE_LIMIT_KEYWORDS):
        msg = (data.get("msg") or data.get("message") or "上游限流或并发超限") if isinstance(data, dict) else "上游限流或并发超限"
        return True, "rate_limit", msg

    if _is_exhausted(200, text):
        msg = (data.get("msg") or data.get("message") or "当前账号额度已耗尽") if isinstance(data, dict) else "当前账号额度已耗尽"
        return True, "insufficient_quota", msg

    if not isinstance(data, dict):
        return False, "", ""

    code = data.get("code")
    if code is not None and code not in (0, 200, "0", "200"):
        msg = str(data.get("msg") or data.get("message") or f"上游错误码 {code}")
        low_msg = msg.lower()
        if any(k in low_msg for k in _RATE_LIMIT_KEYWORDS) or code in (1301, 1302):
            return True, "rate_limit", msg
        if any(k in low_msg for k in _EXHAUST_KEYWORDS) or code in (1214, 1215):
            return True, "insufficient_quota", msg
        return True, "upstream_error", msg

    if "error" in data and isinstance(data["error"], (dict, str)):
        err = data["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        err_type = err.get("type", "upstream_error") if isinstance(err, dict) else "upstream_error"
        low_msg = msg.lower()
        if any(k in low_msg for k in _RATE_LIMIT_KEYWORDS) or err_type in ("rate_limit_error", "rate_limit"):
            return True, "rate_limit", msg
        if any(k in low_msg for k in _EXHAUST_KEYWORDS) or err_type == "insufficient_quota":
            return True, "insufficient_quota", msg
        return True, err_type, msg

    if data.get("type") == "error":
        msg = str(data.get("message") or (data.get("error") or {}).get("message") or "上游请求失败")
        low_msg = msg.lower()
        if any(k in low_msg for k in _RATE_LIMIT_KEYWORDS):
            return True, "rate_limit", msg
        if any(k in low_msg for k in _EXHAUST_KEYWORDS):
            return True, "insufficient_quota", msg
        return True, "upstream_error", msg

    return False, "", ""


def _select_candidate(
    preferred_provider: str,
    tried: set[str],
    model: str = "",
    allowed_groups: list[str] | None = None,
    session_key: str = "",
) -> Account | None:
    acc = store.select(
        preferred_provider,
        skip_ids=tried,
        model=model,
        allowed_groups=allowed_groups,
        session_key=session_key,
    )
    if acc is not None:
        return acc
    for p in ("zai", "bigmodel"):
        if p != preferred_provider:
            alt = store.select(
                p,
                skip_ids=tried,
                model=model,
                allowed_groups=allowed_groups,
                session_key=session_key,
            )
            if alt is not None:
                return alt
    return None


def _mark(
    account: Account,
    status_value: str,
    error: str | None = None,
    retry_after: int | None = None,
) -> None:
    account.status = status_value
    account.last_error = error
    if error:
        account.last_switch_reason = error
        account.last_switched_at = time.time()
    if status_value == Status.COOLING:
        account.consecutive_errors += 1
        backoff = _compute_backoff(account, retry_after=retry_after)
        account.cooling_until = time.time() + backoff
    elif status_value == Status.INVALID:
        account.consecutive_errors += 1
    store.update_account(account)


def _last_user_text(body: dict) -> str:
    for msg in reversed(body.get("messages") or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    return part.get("text", "")
    return ""


def _safe_json(text: str):
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def _emit_alert_bg(event: str, title: str, message: str) -> None:
    try:
        asyncio.create_task(notifier.emit(event, title, message))
    except RuntimeError:
        pass


# ── 模型列表 ─────────────────────────────────────────────────────────────────

@router.get("/v1/models", dependencies=[Depends(verify_gateway_key)])
async def list_models():
    """同时兼容 OpenAI 与 Anthropic 标准的模型列表（包含自定义别名）。"""
    routes = store.model_routes()
    aliases = routes.get("aliases") or {}
    seen: list[str] = list(BASE_MODELS)
    for alias in aliases.keys():
        if alias not in seen and alias.lower() not in {m.lower() for m in seen}:
            seen.append(alias)

    created_ts = 1735689600
    return {
        "object": "list",
        "data": [
            {
                "id": m,
                "object": "model",
                "type": "model",
                "created": created_ts,
                "created_at": "2025-01-01T00:00:00Z",
                "owned_by": "zcode",
                "display_name": m,
            }
            for m in seen
        ],
    }


# ── 核心统一调度器 ───────────────────────────────────────────────────────────

async def _dispatch_gateway(
    request: Request,
    protocol: str,  # "openai" | "anthropic" | "responses"
    raw_model: str,
    anthropic_body: dict,
    auth_ctx: GatewayAuthContext,
    include_usage: bool = False,
):
    req_t0 = time.time()
    req_id = secrets.token_hex(4)
    is_stream = bool(anthropic_body.get("stream", False))
    provider_hint, model_chain = _resolve_model_chain(raw_model)
    primary_model = model_chain[0]

    # 多租户模型白名单校验（校验通过后再扣减 RPM 额度）
    auth_ctx.check_model_allowed(raw_model, primary_model)
    auth_ctx.consume_rpm()

    incoming_headers = dict(request.headers)
    provider = _detect_provider(provider_hint, request.headers, auth_ctx.allowed_groups)
    session_key = _compute_session_key(anthropic_body, request.headers)
    port = request.url.port or settings.PORT
    chat_id = f"chatcmpl-{secrets.token_hex(12)}"
    resp_id = f"resp_{secrets.token_hex(12)}"

    logs.req(req_id, f"[{protocol.upper()}] {raw_model}->{primary_model}", is_stream, _last_user_text(anthropic_body))
    telemetry.on_request_start(protocol)
    completed = False

    auto_sw = store.auto_switch()
    total_accs = len(store.list_accounts())
    max_attempts = max(MAX_ACCOUNT_ATTEMPTS, total_accs) if auto_sw else 1
    switched_count = 0
    last_error_response = None
    last_error_text = ""

    # 若开启自动切号，当主模型全池不可用时自动尝试降级链上的备选模型
    models_to_try = model_chain if auto_sw else [primary_model]

    try:
        for m_idx, target_model in enumerate(models_to_try):
            if m_idx > 0:
                logs.warn(req_id, f"模型 {models_to_try[m_idx - 1]} 无可用账号，自动降级至备选模型 {target_model}")

            body = _normalize_anthropic_messages(anthropic_body, target_model)
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            tried: set[str] = set()

            for _ in range(max_attempts):
                account = _select_candidate(
                    provider,
                    tried,
                    model=target_model,
                    allowed_groups=auth_ctx.allowed_groups,
                    session_key=session_key,
                )
                if account is None:
                    break
                tried.add(account.id)
                needs_captcha = account.provider == "zai" and account.mode == "jwt"

                result = await _try_account(
                    req_id=req_id,
                    req_t0=req_t0,
                    protocol=protocol,
                    raw_model=raw_model,
                    target_model=target_model,
                    account=account,
                    body=body,
                    payload=payload,
                    incoming_headers=incoming_headers,
                    port=port,
                    needs_captcha=needs_captcha,
                    auth_ctx=auth_ctx,
                    chat_id=chat_id,
                    resp_id=resp_id,
                    include_usage=include_usage,
                    switched_count=switched_count,
                )
                if result is _NEXT_ACCOUNT:
                    switched_count += 1
                    continue
                if isinstance(result, tuple) and result[0] is _NEXT_ACCOUNT:
                    switched_count += 1
                    last_error_response = result[1]
                    last_error_text = result[2] if len(result) > 2 else ""
                    continue
                completed = True
                return result
    except Exception as exc:
        if not completed:
            dur_ms = int((time.time() - req_t0) * 1000)
            telemetry.on_request_end({
                "ts": time.time(),
                "req_id": req_id,
                "protocol": protocol,
                "model": raw_model,
                "mapped_model": primary_model,
                "provider": provider,
                "account_id": "",
                "account_name": "",
                "api_key_id": auth_ctx.key_id,
                "api_key_name": auth_ctx.key_name,
                "status_code": 500,
                "stream": is_stream,
                "input_tokens": 0,
                "output_tokens": 0,
                "ttft_ms": 0,
                "duration_ms": dur_ms,
                "tps": 0.0,
                "switched_count": switched_count,
                "error": f"网关内部异常: {exc}",
            })
        raise

    # 全部模型与账号均不可用
    dur_ms = int((time.time() - req_t0) * 1000)
    err_msg = last_error_text or "所有账号均不可用或额度已用完，请在后台检查账号状态"
    status_code = last_error_response.status_code if last_error_response is not None else 503
    telemetry.on_request_end({
        "ts": time.time(),
        "req_id": req_id,
        "protocol": protocol,
        "model": raw_model,
        "mapped_model": primary_model,
        "provider": provider,
        "account_id": "",
        "account_name": "",
        "api_key_id": auth_ctx.key_id,
        "api_key_name": auth_ctx.key_name,
        "status_code": status_code,
        "stream": is_stream,
        "input_tokens": 0,
        "output_tokens": 0,
        "ttft_ms": 0,
        "duration_ms": dur_ms,
        "tps": 0.0,
        "switched_count": switched_count,
        "error": err_msg,
    })
    _emit_alert_bg("all_exhausted", "账号池全部不可用或额度耗尽", f"请求模型 {raw_model} 失败: {err_msg}")

    if last_error_response is not None:
        return last_error_response

    logs.req_err(req_id, "无可用账号 / 额度均已耗尽")
    return JSONResponse(
        {"error": {"message": err_msg, "type": "insufficient_quota" if protocol != "anthropic" else "no_available_account"}},
        status_code=503,
    )


async def _try_account(
    req_id: str,
    req_t0: float,
    protocol: str,
    raw_model: str,
    target_model: str,
    account: Account,
    body: dict,
    payload: bytes,
    incoming_headers: dict,
    port: int,
    needs_captcha: bool,
    auth_ctx: GatewayAuthContext,
    chat_id: str,
    resp_id: str,
    include_usage: bool,
    switched_count: int,
):
    """尝试用单个账号转发请求，完整管理 inflight 计数、连接池、退避冷却与可观测采集。"""
    account.inflight += 1
    stream_handed_off = False
    proxy_url = http_pool.resolve_proxy(account.proxy_url, store.global_proxy())
    client = http_pool.get_client(proxy_url)

    try:
        for _attempt in range(MAX_CAPTCHA_RETRIES):
            verify_param = None
            if needs_captcha:
                try:
                    verify_param = await captcha_manager.get_verify_param(port)
                except Exception as err:  # noqa: BLE001
                    logs.req_err(req_id, f"人机校验失败: {err}")
                    account.fail_count += 1
                    _mark(account, Status.COOLING if account.fail_count >= 2 else account.status, f"人机校验失败: {err}")
                    err_resp = JSONResponse(
                        {"error": {"message": f"无法完成人机校验: {err}", "type": "captcha_error"}},
                        status_code=500,
                    )
                    if store.auto_switch():
                        return (_NEXT_ACCOUNT, err_resp, f"人机校验失败: {err}")
                    return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), 500, switched_count, f"人机校验失败: {err}", err_resp)

            try:
                url, headers = build_request(account, body, verify_param, incoming_headers)
            except RuntimeError as err:
                _mark(account, Status.INVALID, str(err))
                _emit_alert_bg("account_invalid", f"账号 {account.name} 凭证无效", str(err))
                err_resp = JSONResponse({"error": {"message": str(err), "type": "invalid_credentials"}}, status_code=401)
                if store.auto_switch():
                    return (_NEXT_ACCOUNT, err_resp, str(err))
                return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), 401, switched_count, str(err), err_resp)

            cm = client.stream("POST", url, headers=headers, content=payload)
            try:
                resp = await cm.__aenter__()
            except (httpx.HTTPError, asyncio.TimeoutError, Exception) as err:
                account.fail_count += 1
                _mark(account, Status.COOLING, f"连接异常: {err}")
                logs.warn(req_id, f"账号 {account.name} 连接异常: {err}，自动切换下一个可用账号")
                err_resp = JSONResponse({"error": {"message": f"账号连接失败: {err}", "type": "connection_error"}}, status_code=502)
                if store.auto_switch():
                    return (_NEXT_ACCOUNT, err_resp, f"连接异常: {err}")
                return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), 502, switched_count, f"连接异常: {err}", err_resp)

            status_code = resp.status_code

            if status_code >= 400:
                text = (await resp.aread()).decode("utf-8", "ignore")
                retry_after = _parse_retry_after(resp)
                await cm.__aexit__(None, None, None)

                if status_code == 403 and _is_captcha_error(text) and needs_captcha:
                    captcha_manager.invalidate()
                    logs.warn(req_id, f"账号 {account.name} 验证码失效，刷新重试")
                    continue

                if _is_exhausted(status_code, text):
                    _mark(account, Status.EXHAUSTED, "额度已用完")
                    logs.warn(req_id, f"账号 {account.name} 额度用完 (HTTP {status_code})，自动切换下一个可用账号")
                    schedule_debounced_refresh(account)
                    err_resp = JSONResponse({"error": {"message": "当前账号额度已耗尽", "type": "insufficient_quota"}}, status_code=402)
                    if store.auto_switch():
                        return (_NEXT_ACCOUNT, err_resp, "当前账号额度已耗尽")
                    return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), 402, switched_count, "当前账号额度已耗尽", err_resp)

                if status_code in (401, 403):
                    _mark(account, Status.INVALID, f"鉴权失败 HTTP {status_code}")
                    _emit_alert_bg("account_invalid", f"账号 {account.name} 鉴权失败", f"HTTP {status_code}: {text[:150]}")
                    logs.warn(req_id, f"账号 {account.name} 鉴权失败 HTTP {status_code}，自动切换下一个可用账号")
                    err_resp = JSONResponse({"error": {"message": f"上游鉴权失败 HTTP {status_code}", "type": "auth_error"}}, status_code=status_code)
                    if store.auto_switch():
                        return (_NEXT_ACCOUNT, err_resp, f"鉴权失败 HTTP {status_code}")
                    return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), status_code, switched_count, f"鉴权失败 HTTP {status_code}", err_resp)

                if status_code == 429:
                    _mark(account, Status.COOLING, "上游限流 429", retry_after=retry_after)
                    logs.warn(req_id, f"账号 {account.name} 被限流 429，自动切换下一个可用账号")
                    err_resp = JSONResponse({"error": {"message": "上游限流 429", "type": "rate_limit_error"}}, status_code=429)
                    if store.auto_switch():
                        return (_NEXT_ACCOUNT, err_resp, "上游限流 429")
                    return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), 429, switched_count, "上游限流 429", err_resp)

                account.fail_count += 1
                if status_code >= 500 or account.fail_count >= 2:
                    _mark(account, Status.COOLING, f"上游错误 HTTP {status_code}: {text[:160]}", retry_after=retry_after)
                else:
                    account.last_error = f"上游错误 HTTP {status_code}: {text[:160]}"
                    store.update_account(account)

                err_data = _safe_json(text) or {"error": {"message": text[:500], "type": "upstream_error"}}
                err_resp = JSONResponse(err_data, status_code=status_code)
                if store.auto_switch() and status_code >= 500:
                    logs.warn(req_id, f"账号 {account.name} 请求失败 HTTP {status_code}，自动切换下一个可用账号")
                    return (_NEXT_ACCOUNT, err_resp, f"上游错误 HTTP {status_code}")
                return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, bool(body.get("stream")), status_code, switched_count, f"HTTP {status_code}: {text[:160]}", err_resp)

            content_type = resp.headers.get("content-type", "")
            is_stream = bool(body.get("stream"))
            trace_headers = {
                "X-ZCode-Request-Id": req_id,
                "X-ZCode-Model": urllib.parse.quote(str(target_model or ""), safe=".-_/:"),
                "X-ZCode-Account": urllib.parse.quote(str(account.name or ""), safe=".-_@"),
            }

            # ── 非流式或上游直接返回 JSON ──
            if not is_stream or "application/json" in content_type:
                text = (await resp.aread()).decode("utf-8", "ignore")
                await cm.__aexit__(None, None, None)
                data = _safe_json(text)

                is_biz_err, err_type, err_msg = _check_business_error(data, text)
                if is_biz_err:
                    if err_type == "rate_limit":
                        _mark(account, Status.COOLING, f"上游限流: {err_msg}")
                        err_resp = JSONResponse({"error": {"message": err_msg, "type": "rate_limit_error"}}, status_code=429)
                        code_num = 429
                    elif err_type == "insufficient_quota":
                        _mark(account, Status.EXHAUSTED, err_msg)
                        schedule_debounced_refresh(account)
                        err_resp = JSONResponse({"error": {"message": err_msg, "type": "insufficient_quota"}}, status_code=402)
                        code_num = 402
                    else:
                        account.fail_count += 1
                        _mark(account, Status.COOLING, f"业务报错: {err_msg}")
                        err_resp = JSONResponse(data if isinstance(data, dict) else {"error": {"message": err_msg, "type": err_type}}, status_code=400)
                        code_num = 400

                    if store.auto_switch():
                        return (_NEXT_ACCOUNT, err_resp, err_msg)
                    return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, is_stream, code_num, switched_count, err_msg, err_resp)

                # 成功：更新账号状态
                account.use_count += 1
                account.fail_count = 0
                account.consecutive_errors = 0
                account.last_used_at = time.time()
                if account.status in (Status.COOLING, Status.EXHAUSTED):
                    account.status = Status.ACTIVE
                    account.cooling_until = None
                store.set_active_account(account.id)
                store.update_account(account)

                usage = (data or {}).get("usage") or {}
                in_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                dur_ms = max(1, int((time.time() - req_t0) * 1000))
                tps = round(out_tok / max(0.01, dur_ms / 1000.0), 2) if out_tok else 0.0

                auth_ctx.record_usage(in_tok + out_tok)
                schedule_debounced_refresh(account)
                telemetry.on_request_end({
                    "ts": time.time(),
                    "req_id": req_id,
                    "protocol": protocol,
                    "model": raw_model,
                    "mapped_model": target_model,
                    "provider": account.provider,
                    "account_id": account.id,
                    "account_name": account.name,
                    "api_key_id": auth_ctx.key_id,
                    "api_key_name": auth_ctx.key_name,
                    "status_code": status_code,
                    "stream": False,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "ttft_ms": dur_ms,
                    "duration_ms": dur_ms,
                    "tps": tps,
                    "switched_count": switched_count,
                    "error": "",
                })
                logs.req_ok(req_id, out_tok)

                if protocol == "openai":
                    return JSONResponse(anthropic_to_openai_response(data or {}, raw_model, chat_id), status_code=status_code, headers=trace_headers)
                if protocol == "responses":
                    return JSONResponse(anthropic_to_responses_response(data or {}, raw_model, resp_id), status_code=status_code, headers=trace_headers)
                return JSONResponse(data or {}, status_code=status_code, headers=trace_headers)

            # ── 流式响应：预读首块探活 ──
            aiter = resp.aiter_bytes()
            first_chunk = b""
            try:
                first_chunk = await aiter.__anext__()
            except StopAsyncIteration:
                first_chunk = b""
            except Exception as err:
                await cm.__aexit__(None, None, None)
                account.fail_count += 1
                _mark(account, Status.COOLING, f"流首包读取失败: {err}")
                logs.warn(req_id, f"账号 {account.name} 流首包读取异常: {err}，自动切换下一个可用账号")
                err_resp = JSONResponse({"error": {"message": f"流读取异常: {err}", "type": "stream_read_error"}}, status_code=502)
                if store.auto_switch():
                    return (_NEXT_ACCOUNT, err_resp, f"流首包读取失败: {err}")
                return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, True, 502, switched_count, f"流首包读取失败: {err}", err_resp)

            first_str = first_chunk.decode("utf-8", "ignore") if first_chunk else ""
            if "error" in first_str.lower() and ("event: error" in first_str or '"type": "error"' in first_str or '"type":"error"' in first_str):
                await cm.__aexit__(None, None, None)
                low_first = first_str.lower()
                if any(k in low_first for k in _RATE_LIMIT_KEYWORDS):
                    _mark(account, Status.COOLING, "上游流式限流 429")
                    err_resp = JSONResponse({"error": {"message": "上游流式限流", "type": "rate_limit_error"}}, status_code=429)
                    code_num, reason = 429, "上游流式限流 429"
                elif _is_exhausted(200, first_str):
                    _mark(account, Status.EXHAUSTED, "额度已用完")
                    schedule_debounced_refresh(account)
                    err_resp = JSONResponse({"error": {"message": "当前账号额度已耗尽", "type": "insufficient_quota"}}, status_code=402)
                    code_num, reason = 402, "额度已用完"
                else:
                    account.fail_count += 1
                    _mark(account, Status.COOLING, f"上游流式报错: {first_str[:160]}")
                    err_resp = JSONResponse({"error": {"message": f"上游流式报错: {first_str[:200]}", "type": "upstream_error"}}, status_code=500)
                    code_num, reason = 500, f"上游流式报错: {first_str[:160]}"
                if store.auto_switch():
                    return (_NEXT_ACCOUNT, err_resp, reason)
                return _finalize_error(req_id, req_t0, protocol, raw_model, target_model, account, auth_ctx, True, code_num, switched_count, reason, err_resp)

            # 首包正常：更新账号并移交流生命周期
            ttft_ms = max(1, int((time.time() - req_t0) * 1000))
            account.use_count += 1
            account.fail_count = 0
            account.consecutive_errors = 0
            account.last_used_at = time.time()
            if account.status in (Status.COOLING, Status.EXHAUSTED):
                account.status = Status.ACTIVE
                account.cooling_until = None
            store.set_active_account(account.id)
            store.update_account(account)

            stream_stats: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}

            async def _iter_with_first():
                if first_chunk:
                    yield first_chunk
                async for chunk in aiter:
                    yield chunk

            def _record_stream_finish(err_text: str = "") -> None:
                in_tok = int(stream_stats.get("input_tokens") or 0)
                out_tok = int(stream_stats.get("output_tokens") or 0)
                dur_ms = max(1, int((time.time() - req_t0) * 1000))
                tps = round(out_tok / max(0.01, dur_ms / 1000.0), 2) if out_tok else 0.0
                auth_ctx.record_usage(in_tok + out_tok)
                schedule_debounced_refresh(account)
                telemetry.on_request_end({
                    "ts": time.time(),
                    "req_id": req_id,
                    "protocol": protocol,
                    "model": raw_model,
                    "mapped_model": target_model,
                    "provider": account.provider,
                    "account_id": account.id,
                    "account_name": account.name,
                    "api_key_id": auth_ctx.key_id,
                    "api_key_name": auth_ctx.key_name,
                    "status_code": status_code if not err_text else 502,
                    "stream": True,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "ttft_ms": ttft_ms,
                    "duration_ms": dur_ms,
                    "tps": tps,
                    "switched_count": switched_count,
                    "error": err_text,
                })

            out_headers = {
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                **trace_headers,
            }

            if protocol == "openai":
                class _WrappedResp:
                    def aiter_bytes(self):
                        return _iter_with_first()

                async def _openai_stream_wrap():
                    err_text = ""
                    try:
                        async for chunk in stream_anthropic_to_openai(
                            _WrappedResp(), chat_id, raw_model, include_usage=include_usage, stats=stream_stats
                        ):
                            yield chunk.encode("utf-8")
                        logs.req_ok(req_id, stream_stats.get("output_tokens", 0))
                    except Exception as err:
                        err_text = f"OpenAI 流传输中断: {err}"
                        logs.req_err(req_id, err_text)
                    finally:
                        await cm.__aexit__(None, None, None)
                        account.inflight = max(0, account.inflight - 1)
                        _record_stream_finish(err_text)

                sr = StreamingResponse(
                    _openai_stream_wrap(),
                    status_code=status_code,
                    media_type="text/event-stream",
                    headers=out_headers,
                )
                stream_handed_off = True
                return sr

            if protocol == "responses":
                class _WrappedResp2:
                    def aiter_bytes(self):
                        return _iter_with_first()

                async def _responses_stream_wrap():
                    err_text = ""
                    try:
                        async for chunk in stream_anthropic_to_responses(
                            _WrappedResp2(), resp_id, raw_model, stats=stream_stats
                        ):
                            yield chunk.encode("utf-8")
                        logs.req_ok(req_id, stream_stats.get("output_tokens", 0))
                    except Exception as err:
                        err_text = f"Responses 流传输中断: {err}"
                        logs.req_err(req_id, err_text)
                    finally:
                        await cm.__aexit__(None, None, None)
                        account.inflight = max(0, account.inflight - 1)
                        _record_stream_finish(err_text)

                sr = StreamingResponse(
                    _responses_stream_wrap(),
                    status_code=status_code,
                    media_type="text/event-stream",
                    headers=out_headers,
                )
                stream_handed_off = True
                return sr

            # 原生 Anthropic SSE 透传（同时轻量解析 usage / token 计数）
            async def _anthropic_stream_wrap():
                err_text = ""
                buf = ""
                est_out = 0
                try:
                    async for chunk in _iter_with_first():
                        yield chunk
                        buf += chunk.decode("utf-8", "ignore")
                        while "\n" in buf:
                            line, _, buf = buf.partition("\n")
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            raw_d = line[5:].strip()
                            if not raw_d.startswith("{"):
                                continue
                            try:
                                ev = json.loads(raw_d)
                                et = ev.get("type")
                                if et == "message_start":
                                    u = (ev.get("message") or {}).get("usage") or {}
                                    if u.get("input_tokens"):
                                        stream_stats["input_tokens"] = int(u["input_tokens"])
                                elif et == "content_block_delta":
                                    d = ev.get("delta") or {}
                                    piece = d.get("text") or d.get("thinking") or d.get("partial_json") or ""
                                    if piece:
                                        est_out += max(1, estimate_tokens(piece))
                                elif et == "message_delta":
                                    u = ev.get("usage") or {}
                                    if u.get("output_tokens"):
                                        stream_stats["output_tokens"] = int(u["output_tokens"])
                            except Exception:
                                pass
                    if stream_stats["output_tokens"] == 0 and est_out > 0:
                        stream_stats["output_tokens"] = est_out
                    logs.req_ok(req_id, stream_stats.get("output_tokens", 0))
                except Exception as err:  # noqa: BLE001
                    err_text = f"流传输中断: {err}"
                    logs.req_err(req_id, err_text)
                finally:
                    await cm.__aexit__(None, None, None)
                    account.inflight = max(0, account.inflight - 1)
                    _record_stream_finish(err_text)

            sr = StreamingResponse(
                _anthropic_stream_wrap(),
                status_code=status_code,
                media_type=content_type or "text/event-stream",
                headers=out_headers,
            )
            stream_handed_off = True
            return sr

        # 验证码连续失败
        account.fail_count += 1
        _mark(account, Status.COOLING, "验证码连续失败")
        logs.warn(req_id, f"账号 {account.name} 验证码连续失败，自动切换下一个可用账号")
        return _NEXT_ACCOUNT
    finally:
        if not stream_handed_off:
            account.inflight = max(0, account.inflight - 1)


def _finalize_error(
    req_id: str,
    req_t0: float,
    protocol: str,
    raw_model: str,
    target_model: str,
    account: Account,
    auth_ctx: GatewayAuthContext,
    is_stream: bool,
    status_code: int,
    switched_count: int,
    err_msg: str,
    resp: JSONResponse,
) -> JSONResponse:
    dur_ms = max(1, int((time.time() - req_t0) * 1000))
    telemetry.on_request_end({
        "ts": time.time(),
        "req_id": req_id,
        "protocol": protocol,
        "model": raw_model,
        "mapped_model": target_model,
        "provider": account.provider,
        "account_id": account.id,
        "account_name": account.name,
        "api_key_id": auth_ctx.key_id,
        "api_key_name": auth_ctx.key_name,
        "status_code": status_code,
        "stream": is_stream,
        "input_tokens": 0,
        "output_tokens": 0,
        "ttft_ms": 0,
        "duration_ms": dur_ms,
        "tps": 0.0,
        "switched_count": switched_count,
        "error": err_msg,
    })
    return resp


# ── 三大协议公开端点 ─────────────────────────────────────────────────────────

@router.post("/v1/chat/completions")
async def chat_completions(request: Request, auth_ctx: GatewayAuthContext = Depends(verify_gateway_key)):
    """OpenAI Chat Completions 兼容端点（含 tools / thinking / vision / include_usage）。"""
    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request_error"}}, status_code=400)

    raw_model = str(raw_body.get("model") or "GLM-5.3")
    stream_opts = raw_body.get("stream_options") or {}
    include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))
    anthropic_body = await openai_to_anthropic_body_async(raw_body, http_client=http_pool.get_client(store.global_proxy()))
    return await _dispatch_gateway(
        request=request,
        protocol="openai",
        raw_model=raw_model,
        anthropic_body=anthropic_body,
        auth_ctx=auth_ctx,
        include_usage=include_usage,
    )


@router.post("/v1/messages")
async def messages(request: Request, auth_ctx: GatewayAuthContext = Depends(verify_gateway_key)):
    """Anthropic Messages 原生兼容端点。"""
    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request"}}, status_code=400)

    raw_model = str(raw_body.get("model") or "GLM-5.3")
    return await _dispatch_gateway(
        request=request,
        protocol="anthropic",
        raw_model=raw_model,
        anthropic_body=raw_body,
        auth_ctx=auth_ctx,
    )


@router.post("/v1/responses")
async def responses_api(request: Request, auth_ctx: GatewayAuthContext = Depends(verify_gateway_key)):
    """OpenAI Responses API 兼容端点（适配新版 OpenAI SDK / Codex CLI）。"""
    try:
        raw_body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse({"error": {"message": "请求体不是合法 JSON", "type": "invalid_request_error"}}, status_code=400)

    raw_model = str(raw_body.get("model") or "GLM-5.3")
    anthropic_body = responses_to_anthropic_body(raw_body)
    return await _dispatch_gateway(
        request=request,
        protocol="responses",
        raw_model=raw_model,
        anthropic_body=anthropic_body,
        auth_ctx=auth_ctx,
    )
