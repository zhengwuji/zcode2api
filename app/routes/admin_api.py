"""后台管理 API：/admin/api/*（账号池、多租户密钥、模型路由、监控日志流、告警配置与设置）。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..auth_admin import verify_admin_key
from ..claim import auto_claim_account, preview_plans, submit_claim
from ..models import LB_STRATEGIES, PROVIDERS, Status
from ..notifier import notifier
from ..oauth import ZaiAuthFlow
from ..quota import fetch_quota, refresh_accounts
from ..store import DEFAULT_MODEL_ROUTES, store
from ..telemetry import telemetry
from ..zcode_importer import capture_and_import_live, import_all_from_local

router = APIRouter(prefix="/admin/api", dependencies=[Depends(verify_admin_key)])

# 进行中的 OAuth 登录流程（flow_id -> (ZaiAuthFlow, created_at)），带 TTL 清理防内存泄漏
_login_flows: dict[str, tuple[ZaiAuthFlow, float]] = {}
_LOGIN_FLOW_TTL = 600.0


def _prune_login_flows() -> None:
    now = time.time()
    expired = [fid for fid, (_, ts) in _login_flows.items() if now - ts > _LOGIN_FLOW_TTL]
    for fid in expired:
        _login_flows.pop(fid, None)


# ── 鉴权探针 ─────────────────────────────────────────────────────────────────
@router.get("/verify")
async def verify():
    return {"status": "ok"}


# ── 账号列表 + 概览统计 ──────────────────────────────────────────────────────
@router.get("/accounts")
async def list_accounts():
    now = time.time()
    active_id = store.get_active_account_id()
    accounts = [a.public_view() for a in store.list_accounts()]
    stats = {
        "total": len(accounts), "active": 0, "exhausted": 0,
        "cooling": 0, "invalid": 0, "disabled": 0,
        "calls": 0, "fail": 0,
    }
    for a in accounts:
        st = a["status"]
        if st in stats:
            stats[st] += 1
        stats["calls"] += a["use_count"]
        stats["fail"] += a["fail_count"]
    return {
        "accounts": accounts,
        "stats": stats,
        "providers": list(PROVIDERS),
        "groups": store.list_groups(),
        "active_id": active_id,
        "lb_strategy": store.lb_strategy(),
        "ts": now,
    }


# ── 手动切换主选账号 ─────────────────────────────────────────────────────────
@router.post("/accounts/{account_id}/switch")
async def switch_account(account_id: str):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    store.set_active_account(account_id, "在网页后台手动切换")
    try:
        from ..zcode_importer import sync_zcode_config_and_proxy
        from proxy.account_info import update_config_yaml_provider
        sync_zcode_config_and_proxy({
            "provider": acc.provider,
            "name": acc.name,
            "secret": acc.secret,
            "user_id": acc.id,
        })
        update_config_yaml_provider(acc.provider, target_file="config.yaml")
        update_config_yaml_provider(acc.provider, port=8085, target_file="config_backend.yaml")
    except Exception:
        pass
    return {"ok": True, "active_id": account_id, "name": acc.name}


@router.get("/status")
async def status_info():
    return {
        "providers": list(PROVIDERS),
        "groups": store.list_groups(),
        "gateway_key_set": bool(store.gateway_key()),
        "auto_claim": store.auto_claim(),
        "auto_switch": store.auto_switch(),
        "lb_strategy": store.lb_strategy(),
        "global_proxy": store.global_proxy(),
        "quota_pool": {
            p: sum(1 for a in store.list_accounts(p) if a.is_selectable())
            for p in PROVIDERS
        },
        "health": telemetry.health_snapshot(),
    }


# ── 新增账号 ─────────────────────────────────────────────────────────────────
@router.post("/accounts")
async def add_accounts(payload: dict = Body(...)):
    provider = payload.get("provider", "zai")
    if provider not in PROVIDERS:
        raise HTTPException(400, "不支持的 provider")
    tokens = payload.get("tokens") or []
    if isinstance(tokens, str):
        tokens = [t.strip() for t in tokens.splitlines() if t.strip()]
    tokens = [t.strip() for t in tokens if t and t.strip()]
    if not tokens:
        raise HTTPException(400, "请输入至少一个 Token / API Key")

    group_name = str(payload.get("group_name") or "default").strip() or "default"
    proxy_url = str(payload.get("proxy_url") or "").strip()

    added = []
    for tok in dict.fromkeys(tokens):
        name = payload.get("name") or f"{provider}-{len(store.list_accounts(provider)) + 1}"
        acc = store.add_account(provider, name, tok, group_name=group_name, proxy_url=proxy_url)
        added.append(acc.id)

    fresh = [a for a in store.list_accounts(provider) if a.id in added and (a.mode == "jwt" or (a.provider == "bigmodel" and a.api_key))]
    if fresh:
        await refresh_accounts(fresh)
    return {"count": len(added), "ids": added}


# ── 删除账号 ─────────────────────────────────────────────────────────────────
@router.delete("/accounts")
async def delete_accounts(ids: list[str] = Body(...)):
    deleted = 0
    for aid in ids:
        acc = store.find_any(aid)
        if acc and store.remove_account(acc.provider, aid):
            deleted += 1
    return {"deleted": deleted}


# ── 编辑账号（支持分组、独立代理与重置设备指纹）──────────────────────────────
@router.put("/accounts/{account_id}")
async def edit_account(account_id: str, payload: dict = Body(...)):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if "name" in payload and payload["name"]:
        acc.name = str(payload["name"]).strip()
    if "group_name" in payload:
        acc.group_name = str(payload["group_name"] or "default").strip() or "default"
    if "proxy_url" in payload:
        acc.proxy_url = str(payload["proxy_url"] or "").strip()
    if payload.get("reset_device_mid"):
        acc.device_mid = str(uuid.uuid4())
    secret = payload.get("token") or payload.get("secret")
    if secret:
        secret = secret.strip()
        acc.mode = "jwt" if secret.count(".") == 2 else "apiKey"
        acc.jwt_token = secret if acc.mode == "jwt" else None
        acc.api_key = None if acc.mode == "jwt" else secret
        acc.status = Status.ACTIVE
        acc.last_error = None
        acc.consecutive_errors = 0
        acc.refresh_jwt_exp()
    store.update_account(acc)
    return {"ok": True, "account": acc.public_view()}


# ── 启用 / 禁用 ──────────────────────────────────────────────────────────────
@router.post("/accounts/{account_id}/enabled")
async def set_enabled(account_id: str, payload: dict = Body(...)):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    enabled = bool(payload.get("enabled", True))
    store.set_enabled(acc.provider, account_id, enabled)
    return {"ok": True}


# ── 刷新额度 ─────────────────────────────────────────────────────────────────
@router.post("/accounts/refresh")
async def refresh(payload: dict = Body(default=None)):
    payload = payload or {}
    if payload.get("all"):
        targets = [a for a in store.list_accounts() if a.mode == "jwt" or (a.provider == "bigmodel" and a.api_key)]
    else:
        ids = set(payload.get("ids") or [])
        targets = [a for a in store.list_accounts() if a.id in ids and (a.mode == "jwt" or (a.provider == "bigmodel" and a.api_key))]
    summary = await refresh_accounts(targets)
    return {"summary": summary, "count": len(targets)}


@router.post("/accounts/{account_id}/refresh")
async def refresh_one(account_id: str):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if acc.mode != "jwt" and not (acc.provider == "bigmodel" and acc.api_key):
        return {"ok": False, "message": "仅 Coding Plan (JWT) 或支持用量的账号支持额度查询"}
    res = await fetch_quota(acc)
    return {"ok": "error" not in res, "result": res, "account": acc.public_view()}


# ── OAuth 登录（带 TTL 清理）──────────────────────────────────────────────────
@router.post("/login/start")
async def login_start(request: Request):
    _prune_login_flows()
    provider = "zai"
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("provider") in ("zai", "bigmodel"):
            provider = body["provider"]
    except Exception:
        pass

    flow = ZaiAuthFlow(provider=provider)
    try:
        flow_id, authorize_url = await flow.init()
    except Exception as err:  # noqa: BLE001
        raise HTTPException(502, f"登录初始化失败: {err}")
    _login_flows[flow_id] = (flow, time.time())
    return {"flow_id": flow_id, "authorize_url": authorize_url, "provider": provider}


@router.get("/login/poll/{flow_id}")
async def login_poll(flow_id: str):
    _prune_login_flows()
    entry = _login_flows.get(flow_id)
    if not entry:
        raise HTTPException(404, "登录会话不存在或已过期")
    flow, _ = entry
    try:
        data = await flow.poll(flow_id)
    except Exception:
        return {"status": "pending"}

    state = data.get("status")
    if state == "failed":
        _login_flows.pop(flow_id, None)
        return {"status": "failed"}
    if state != "ready":
        return {"status": "pending"}

    provider = getattr(flow, "provider", "zai")
    account_prefix = "oauth-bigmodel" if provider == "bigmodel" else "oauth-login"

    zcode_jwt = data.get("token")
    access_token = (data.get(provider) or data.get("zai") or data.get("bigmodel") or {}).get("access_token")
    account = None
    if zcode_jwt:
        account = store.add_account(provider, account_prefix, zcode_jwt)
    if access_token:
        try:
            api_key = await flow.exchange_api_key(access_token)
            if account is not None and api_key:
                account.api_key = api_key
                store.update_account(account)
            elif api_key:
                account = store.add_account(provider, account_prefix, api_key)
        except Exception:
            pass

    _login_flows.pop(flow_id, None)
    if account is None:
        return {"status": "failed", "message": "未能从授权结果中获取凭证"}

    if account.mode == "jwt":
        await refresh_accounts([account])
    return {"status": "ready", "account": account.public_view()}


# ── 设置 ─────────────────────────────────────────────────────────────────────
@router.get("/settings")
async def get_settings():
    return {
        "admin_key": store.admin_key(),
        "gateway_key": store.gateway_key(),
        "quota_refresh_interval": store.quota_refresh_interval(),
        "auto_claim": store.auto_claim(),
        "auto_switch": store.auto_switch(),
        "lb_strategy": store.lb_strategy(),
        "lb_strategies": list(LB_STRATEGIES),
        "global_proxy": store.global_proxy(),
        "webhooks": store.webhook_config(),
    }


@router.put("/settings")
async def update_settings(payload: dict = Body(...)):
    if "admin_key" in payload:
        key = (payload["admin_key"] or "").strip()
        if not key:
            raise HTTPException(400, "后台密钥不能为空")
        store.set_setting("admin_key", key)
    if "gateway_key" in payload:
        store.set_setting("gateway_key", (payload["gateway_key"] or "").strip())
    if "quota_refresh_interval" in payload:
        try:
            interval = max(0, int(payload["quota_refresh_interval"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "刷新间隔必须是非负整数")
        store.set_setting("quota_refresh_interval", str(interval))
    if "auto_claim" in payload:
        store.set_auto_claim(bool(payload["auto_claim"]))
    if "auto_switch" in payload:
        store.set_auto_switch(bool(payload["auto_switch"]))
    if "lb_strategy" in payload:
        strat = str(payload["lb_strategy"] or "round_robin").strip()
        if strat not in LB_STRATEGIES:
            raise HTTPException(400, f"不支持的调度策略: {strat}")
        store.set_lb_strategy(strat)
    if "global_proxy" in payload:
        store.set_global_proxy(str(payload["global_proxy"] or "").strip())
    if "webhooks" in payload and isinstance(payload["webhooks"], dict):
        store.set_webhook_config(payload["webhooks"])
    return {"ok": True, "gateway_key": store.gateway_key(), "lb_strategy": store.lb_strategy()}


@router.post("/settings/regenerate-key")
async def regenerate_key():
    new_key = store.regenerate_gateway_key()
    return {"ok": True, "gateway_key": new_key}


# ── 多租户子 API Key 管理 ────────────────────────────────────────────────────
@router.get("/keys")
async def list_keys(reveal: bool = Query(default=False)):
    return {
        "master_key": store.gateway_key(),
        "keys": store.list_api_keys(reveal=reveal),
        "groups": store.list_groups(),
    }


@router.post("/keys")
async def create_key(payload: dict = Body(...)):
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "密钥名称不能为空")
    item = store.create_api_key(
        name=name,
        key=payload.get("key") or None,
        allowed_models=payload.get("allowed_models") or [],
        allowed_groups=payload.get("allowed_groups") or [],
        rpm_limit=int(payload.get("rpm_limit") or 0),
        max_tokens=int(payload.get("max_tokens") or 0),
        expires_at=float(payload["expires_at"]) if payload.get("expires_at") else None,
        note=str(payload.get("note") or ""),
    )
    return {"ok": True, "key": item.public_view(reveal_key=True)}


@router.put("/keys/{key_id}")
async def update_key(key_id: str, payload: dict = Body(...)):
    item = store.update_api_key(key_id, payload)
    if not item:
        raise HTTPException(404, "子密钥不存在")
    return {"ok": True, "key": item.public_view(reveal_key=True)}


@router.delete("/keys/{key_id}")
async def delete_key(key_id: str):
    if not store.delete_api_key(key_id):
        raise HTTPException(404, "子密钥不存在")
    return {"ok": True}


# ── 自定义模型别名与降级链 ───────────────────────────────────────────────────
@router.get("/routes")
async def get_model_routes():
    return {
        "routes": store.model_routes(),
        "defaults": DEFAULT_MODEL_ROUTES,
    }


@router.put("/routes")
async def update_model_routes(payload: dict = Body(...)):
    updated = store.set_model_routes(payload)
    return {"ok": True, "routes": updated}


@router.post("/routes/reset")
async def reset_model_routes():
    updated = store.set_model_routes(DEFAULT_MODEL_ROUTES)
    return {"ok": True, "routes": updated}


# ── 可观测性看板、历史日志与 SSE 实时日志流 ──────────────────────────────────
@router.get("/dashboard")
async def get_dashboard(hours: int = Query(default=24, ge=1, le=720)):
    metrics = store.get_dashboard_metrics(hours=hours)
    return {
        **metrics,
        "health": telemetry.health_snapshot(),
        "recent": store.list_request_logs(limit=40),
    }


@router.get("/logs")
async def get_logs(limit: int = Query(default=100, ge=1, le=500), status: str = Query(default="")):
    return {"logs": store.list_request_logs(limit=limit, status_filter=status)}


@router.delete("/logs")
async def clear_logs():
    deleted = store.clear_request_logs()
    return {"ok": True, "deleted": deleted}


@router.get("/logs/stream")
async def stream_logs(request: Request):
    """SSE 实时推送最新网关调用事件流（支持 ?app_key= 鉴权）。"""
    queue = telemetry.subscribe()

    async def _gen():
        try:
            # 先发一次最近缓冲快照
            snap = telemetry.recent_logs(limit=20)
            yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: log\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            telemetry.unsubscribe(queue)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ── Webhook 告警配置与测试 ───────────────────────────────────────────────────
@router.get("/webhooks")
async def get_webhooks():
    return store.webhook_config()


@router.put("/webhooks")
async def update_webhooks(payload: dict = Body(...)):
    updated = store.set_webhook_config(payload)
    return {"ok": True, "webhooks": updated}


@router.post("/webhooks/test")
async def test_webhooks(payload: dict = Body(default=None)):
    payload = payload or {}
    if payload.get("url"):
        res = await notifier._send_one(
            {
                "name": payload.get("name") or "测试通道",
                "type": payload.get("type") or "generic",
                "url": payload.get("url"),
                "enabled": True,
            },
            "test",
            "zcode2api 告警测试",
            "这是一条来自 zcode2api 后台的连通性测试消息，说明 Webhook 告警通道工作正常。",
        )
        return {"ok": res.get("ok", False), "results": [res]}

    results = await notifier.emit(
        "test",
        "zcode2api 告警测试",
        "这是一条来自 zcode2api 后台的连通性测试消息，说明 Webhook 告警通道工作正常。",
        force=True,
    )
    if not results:
        return {"ok": False, "message": "尚未配置任何启用的 Webhook 目标", "results": []}
    return {"ok": all(r.get("ok") for r in results), "results": results}


# ── 刷新资格与套餐领取 ───────────────────────────────────────────────────────
@router.post("/accounts/{account_id}/claim/preview")
async def preview_account_claim(account_id: str):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return await preview_plans(acc)


@router.post("/accounts/{account_id}/claim/submit")
async def submit_account_claim(account_id: str, payload: dict = Body(default=None)):
    acc = store.find_any(account_id)
    if not acc:
        raise HTTPException(404, "账号不存在")
    payload = payload or {}
    plan_id = payload.get("plan_id")
    if plan_id:
        return await submit_claim(acc, plan_id)
    return await auto_claim_account(acc)


@router.post("/claim/refresh-all")
async def claim_refresh_all():
    accounts = [a for a in store.list_accounts() if a.mode == "jwt"]
    results = []
    auto = store.auto_claim()
    for a in accounts:
        if auto:
            res = await auto_claim_account(a)
            results.append({"id": a.id, "name": a.name, "result": res})
        else:
            res = await preview_plans(a)
            results.append({"id": a.id, "name": a.name, "preview": res})
    return {"count": len(accounts), "auto_claimed": auto, "results": results}


# ── 导入 / 导出 ─────────────────────────────────────────────────────────────
@router.get("/export")
async def export_accounts():
    return store.export()


@router.post("/import")
async def import_accounts(payload: dict = Body(...)):
    count = store.import_accounts(payload)
    return {"count": count}


# ── 本地 ZCode 与 Z-Accounts 捕获 / 导入 ─────────────────────────────────────
@router.post("/accounts/capture-zcode")
async def capture_zcode_account():
    ok, msg, accs = capture_and_import_live(store)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    for a in accs:
        asyncio.create_task(fetch_quota(a))
    primary_view = accs[0].public_view() if accs else None
    return {
        "ok": True,
        "message": msg,
        "count": len(accs),
        "account": primary_view,
        "accounts": [a.public_view() for a in accs],
    }


@router.post("/accounts/import-zaccounts")
async def import_zaccounts_all():
    count, names = import_all_from_local(store)
    if count == 0:
        return {"ok": False, "message": "未在 ~/.zcode-switch/accounts 发现已保存的账号快照", "count": 0}
    for p in PROVIDERS:
        for a in store.list_accounts(p):
            if a.name in names:
                asyncio.create_task(fetch_quota(a))
    return {"ok": True, "count": count, "imported": names, "message": f"成功导入 {count} 个账号"}
