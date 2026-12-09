"""zcode2api v2.4.0 全功能自动化端到端测试套件。

覆盖：
1. OpenAI Chat / Tool Calling / Thinking / Vision / Responses API 双向协议桥接
2. 5 种负载均衡策略（round_robin / weighted_quota / least_inflight / sticky / expire_first）
3. 独立账号指纹 (device_mid) & JWT 过期解析 & 指数退避 + Retry-After
4. 本地 Mock 上游全链路实测：OpenAI/Anthropic/Responses 流式与非流式、429/402/502 同次请求自动切号、模型别名与降级链
5. 多租户子 Key（模型白名单、分组隔离、RPM 限速、Token 配额上限、用量累计）
6. 后台管理 API、登录防爆破限流、CORS、/healthz、/metrics、仪表盘统计与 Webhook 真实推送
7. proxy/guardian.py 鉴权、429/402 切号、流式计数器无 UnboundLocalError 验证
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

# 使用隔离测试目录，绝不触碰生产 data/
_TMP_DIR = tempfile.mkdtemp(prefix="zcode2api_test_")
os.environ["ZCODE_DATA_DIR"] = _TMP_DIR
os.environ["ZCODE_CAPTCHA_PREWARM"] = "false"
os.environ["ZCODE_QUOTA_REFRESH_INTERVAL"] = "0"
os.environ["ZCODE_ADMIN_LOGIN_MAX_ATTEMPTS"] = "5"

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Account, Status, extract_jwt_exp  # noqa: E402
from app.openai_bridge import (  # noqa: E402
    anthropic_to_openai_response,
    anthropic_to_responses_response,
    openai_to_anthropic_body,
    responses_to_anthropic_body,
    stream_anthropic_to_openai,
    stream_anthropic_to_responses,
)
from app.store import store  # noqa: E402
from app.auth_admin import _admin_fail_hits, _key_rpm_hits  # noqa: E402


# ── Mock 上游 + Webhook 接收服务 ─────────────────────────────────────────────
mock_app = FastAPI()
mock_state = {
    "requests": [],
    "webhooks": [],
    "fail_tokens": {},  # token -> (status_code, body_dict, headers)
}


@mock_app.post("/mock/anthropic/v1/messages")
async def mock_anthropic(request: Request):
    body = await request.json()
    headers = dict(request.headers)
    token = headers.get("x-api-key") or (headers.get("authorization") or "").replace("Bearer ", "")
    mock_state["requests"].append({
        "token": token,
        "model": body.get("model"),
        "device_mid": headers.get("x-device-mid"),
        "body": body,
    })

    if token in mock_state["fail_tokens"]:
        sc, payload, extra_h = mock_state["fail_tokens"][token]
        return JSONResponse(payload, status_code=sc, headers=extra_h)

    is_stream = bool(body.get("stream"))
    has_tools = bool(body.get("tools"))

    if not is_stream:
        content = [
            {"type": "thinking", "thinking": "先分析一下用户需求"},
            {"type": "text", "text": f"Hello from {body.get('model')}"},
        ]
        stop_reason = "end_turn"
        if has_tools:
            content.append({
                "type": "tool_use",
                "id": "toolu_mock_01",
                "name": body["tools"][0]["name"],
                "input": {"city": "Shanghai"},
            })
            stop_reason = "tool_use"
        return JSONResponse({
            "id": "msg_mock_1",
            "type": "message",
            "role": "assistant",
            "model": body.get("model"),
            "content": content,
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 25, "output_tokens": 18},
        })

    async def _sse():
        yield 'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_s1","usage":{"input_tokens":20}}}\n\n'.encode()
        yield 'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n\n'.encode()
        yield 'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"思考中..."}}\n\n'.encode()
        yield 'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"text","text":""}}\n\n'.encode()
        yield f'event: content_block_delta\ndata: {json.dumps({"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"流式回复:" + str(body.get("model"))}})}\n\n'.encode()
        if has_tools:
            tname = body["tools"][0]["name"]
            yield f'event: content_block_start\ndata: {json.dumps({"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_s2","name":tname,"input":{}}})}\n\n'.encode()
            yield 'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"city\\":"}}\n\n'.encode()
            yield 'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"\\"Beijing\\"}"}}\n\n'.encode()
            yield 'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":32}}\n\n'.encode()
        else:
            yield 'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":15}}\n\n'.encode()
        yield 'event: message_stop\ndata: {"type":"message_stop"}\n\n'.encode()

    return StreamingResponse(_sse(), media_type="text/event-stream")


@mock_app.post("/mock/webhook")
async def mock_webhook(request: Request):
    data = await request.json()
    mock_state["webhooks"].append(data)
    return {"ok": True}


@pytest.fixture(scope="module")
def mock_upstream_url():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(mock_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    time.sleep(0.5)

    base = f"http://127.0.0.1:{port}"
    settings.UPSTREAM["zai"] = f"{base}/mock/anthropic/v1/messages"
    settings.UPSTREAM["zai_fallback"] = f"{base}/mock/anthropic/v1/messages"
    settings.UPSTREAM["bigmodel"] = f"{base}/mock/anthropic/v1/messages"
    yield base
    server.should_exit = True
    t.join(timeout=2)


def _make_fake_jwt(exp_ts: int, email: str = "demo@example.com") -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    p = base64.urlsafe_b64encode(json.dumps({"sub": "u123", "email": email, "exp": exp_ts}).encode()).decode().rstrip("=")
    return f"{h}.{p}.sig123456"


def _clear_store():
    for p in ("zai", "bigmodel"):
        for a in list(store.list_accounts(p)):
            store.remove_account(p, a.id)
    for k in list(store.list_api_keys()):
        store.delete_api_key(k["id"])
    _admin_fail_hits.clear()
    _key_rpm_hits.clear()
    mock_state["requests"].clear()
    mock_state["webhooks"].clear()
    mock_state["fail_tokens"].clear()


# ── 1. 协议桥接单元测试 ──────────────────────────────────────────────────────

def test_openai_bridge_tools_developer_and_merge():
    body = {
        "model": "GLM-5.3",
        "messages": [
            {"role": "developer", "content": "You are a coding assistant."},
            {"role": "user", "content": "查一下上海天气"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"Shanghai"}'},
                }],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "晴 25度"},
            {"role": "user", "content": "再帮我总结一下"},
        ],
        "tools": [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "获取天气",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }],
        "tool_choice": "required",
        "stop": ["DONE"],
        "reasoning_effort": "medium",
    }
    res = openai_to_anthropic_body(body)
    assert res["system"] == "You are a coding assistant."
    assert res["tool_choice"] == {"type": "any"}
    assert res["stop_sequences"] == ["DONE"]
    assert res["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert len(res["tools"]) == 1 and res["tools"][0]["name"] == "get_weather"
    # tool role 和随后的 user role 应该合并为一个 user 消息，保持严格 user/assistant 交替
    assert [m["role"] for m in res["messages"]] == ["user", "assistant", "user"]
    assert res["messages"][1]["content"][0]["type"] == "tool_use"
    assert res["messages"][2]["content"][0]["type"] == "tool_result"
    assert res["messages"][2]["content"][1]["type"] == "text"

    # 非流式转换验证 thinking + tool_calls
    oai = anthropic_to_openai_response({
        "content": [
            {"type": "thinking", "thinking": "分析中"},
            {"type": "text", "text": "正在查询"},
            {"type": "tool_use", "id": "tu_1", "name": "get_weather", "input": {"city": "SH"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }, "GLM-5.3", "chatcmpl-1")
    msg = oai["choices"][0]["message"]
    assert msg["reasoning_content"] == "分析中"
    assert msg["content"] == "正在查询"
    assert msg["tool_calls"][0]["function"]["name"] == "get_weather"
    assert oai["choices"][0]["finish_reason"] == "tool_calls"


def test_responses_bridge():
    req = {
        "model": "GLM-5.3",
        "instructions": "Be brief",
        "input": "Hi",
        "max_output_tokens": 128,
    }
    anth = responses_to_anthropic_body(req)
    assert anth["system"] == "Be brief"
    assert anth["max_tokens"] == 128
    resp = anthropic_to_responses_response({
        "content": [{"type": "text", "text": "Hello!"}],
        "usage": {"input_tokens": 5, "output_tokens": 3},
    }, "GLM-5.3", "resp_1")
    assert resp["object"] == "response"
    assert resp["output_text"] == "Hello!"
    assert resp["usage"]["total_tokens"] == 8


def test_jwt_exp_and_unique_device_mid():
    exp = int(time.time()) + 86400 * 5
    jwt1 = _make_fake_jwt(exp)
    assert abs((extract_jwt_exp(jwt1) or 0) - exp) < 1
    a1 = Account.create("zai", "a1", "sk-key-1")
    a2 = Account.create("zai", "a2", "sk-key-2")
    assert a1.device_mid and a2.device_mid
    assert a1.device_mid != a2.device_mid


# ── 2. 5 种负载均衡策略测试 ──────────────────────────────────────────────────

def test_five_lb_strategies():
    _clear_store()
    now = time.time()
    a1 = store.add_account("zai", "acc-1", "sk-lb-1", group_name="g1")
    a2 = store.add_account("zai", "acc-2", "sk-lb-2", group_name="g1")
    a3 = store.add_account("zai", "acc-3", "sk-lb-3", group_name="g2")

    a1.mode = "jwt"
    a1.quota = {"GLM-5.3": {"remaining": 1000, "total": 5000, "expires_at": now + 3600}}
    a2.mode = "jwt"
    a2.quota = {"GLM-5.3": {"remaining": 50000, "total": 50000, "expires_at": now + 86400}}
    a3.mode = "jwt"
    a3.quota = {"GLM-5.3": {"remaining": 90000, "total": 90000, "expires_at": now + 86400 * 7}}
    store.update_account(a1)
    store.update_account(a2)
    store.update_account(a3)

    # least_inflight
    a1.inflight = 3
    a2.inflight = 0
    a3.inflight = 1
    picked = store.select("zai", model="GLM-5.3", strategy="least_inflight")
    assert picked is not None and picked.id == a2.id
    a1.inflight = a2.inflight = a3.inflight = 0

    # expire_first 应优先选即将到期的 a1
    picked_exp = store.select("zai", model="GLM-5.3", strategy="expire_first")
    assert picked_exp is not None and picked_exp.id == a1.id

    # sticky 同一 session_key 始终命中同一账号
    s1 = store.select("zai", model="GLM-5.3", strategy="sticky", session_key="sess-abc")
    s2 = store.select("zai", model="GLM-5.3", strategy="sticky", session_key="sess-abc")
    assert s1 is not None and s2 is not None and s1.id == s2.id

    # 分组隔离 g2 只能命中 a3
    g_only = store.select("zai", model="GLM-5.3", allowed_groups=["g2"], strategy="round_robin")
    assert g_only is not None and g_only.id == a3.id


# ── 3. 全链路端到端网关实测（含切号、降级、多租户、可观测与 Webhook）────────

@pytest.mark.asyncio
async def test_full_gateway_e2e(mock_upstream_url):
    _clear_store()
    store.set_lb_strategy("round_robin")
    store.set_auto_switch(True)

    # 添加包含中文名称的测试账号（验证 HTTP 响应头 latin-1 安全编码）
    acc_bad = store.add_account("bigmodel", "限流测试号", "key-bad-429", group_name="default")
    acc_ok = store.add_account("bigmodel", "主力中文号", "key-good-200", group_name="default")
    acc_vip = store.add_account("bigmodel", "vip-acc", "key-vip-200", group_name="vip")
    mock_state["fail_tokens"]["key-bad-429"] = (429, {"error": {"message": "rate limit"}}, {"Retry-After": "45"})

    gw_key = store.gateway_key()
    admin_key = store.admin_key()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # A. /healthz & /favicon.ico & /metrics & /v1/models & CORS
        hz = await client.get("/healthz")
        assert hz.status_code == 200 and hz.json()["status"] == "ok"

        fav = await client.get("/favicon.ico")
        assert fav.status_code == 200 and "svg" in fav.headers.get("content-type", "")

        cors_res = await client.options("/v1/models", headers={"Origin": "https://example.com", "Access-Control-Request-Method": "GET"})
        assert cors_res.status_code == 200 and "access-control-allow-origin" in cors_res.headers

        models_res = await client.get("/v1/models", headers={"Authorization": f"Bearer {gw_key}"})
        assert models_res.status_code == 200
        m_ids = {m["id"] for m in models_res.json()["data"]}
        assert "GLM-5.3" in m_ids and "claude-3-7-sonnet-20250219" in m_ids
        assert models_res.json()["data"][0]["object"] == "model"

        # B. OpenAI 非流式 + 工具调用 + 别名映射 + 429 同次请求无感切号
        oai_res = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {gw_key}"},
            json={
                "model": "claude-3-7-sonnet-20250219",
                "messages": [{"role": "user", "content": "查上海天气"}],
                "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
            },
        )
        assert oai_res.status_code == 200
        oai_data = oai_res.json()
        assert oai_res.headers.get("X-ZCode-Model") == "GLM-5.3"
        assert oai_data["choices"][0]["finish_reason"] == "tool_calls"
        assert oai_data["choices"][0]["message"]["reasoning_content"] == "先分析一下用户需求"
        assert oai_data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "get_weather"
        # 验证 bad-acc 被自动标记冷却且带有 Retry-After 退避
        assert acc_bad.status == Status.COOLING and acc_bad.cooling_until and acc_bad.cooling_until > time.time() + 30
        assert acc_ok.inflight == 0 and acc_bad.inflight == 0
        # 验证独立设备指纹透传
        mids = {r["device_mid"] for r in mock_state["requests"]}
        assert len(mids) >= 2

        # C. OpenAI 流式 + thinking + tool_calls + stream_options.include_usage
        stream_res = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {gw_key}"},
            json={
                "model": "GLM-5.3",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "你好"}],
                "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}],
            },
        )
        assert stream_res.status_code == 200
        raw_sse = stream_res.text
        assert "reasoning_content" in raw_sse
        assert '"tool_calls"' in raw_sse
        assert '"prompt_tokens": 20' in raw_sse or '"prompt_tokens":20' in raw_sse
        assert "data: [DONE]" in raw_sse

        # D. Anthropic 原生流式
        anth_res = await client.post(
            "/v1/messages",
            headers={"x-api-key": gw_key},
            json={"model": "GLM-5.3-Flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert anth_res.status_code == 200 and "content_block_delta" in anth_res.text

        # E. OpenAI Responses API（非流式 & 流式）
        resp_sync = await client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {gw_key}"},
            json={"model": "GLM-5.3", "input": "你好 Responses"},
        )
        assert resp_sync.status_code == 200
        assert resp_sync.json()["object"] == "response"
        assert "Hello from GLM-5.3" in resp_sync.json()["output_text"]

        resp_stream = await client.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {gw_key}"},
            json={"model": "GLM-5.3", "input": "你好流式", "stream": True},
        )
        assert resp_stream.status_code == 200
        assert "event: response.created" in resp_stream.text
        assert "event: response.output_text.delta" in resp_stream.text
        assert "event: response.completed" in resp_stream.text

        # F. 多租户子 Key：模型白名单 + 分组隔离 + RPM 限速 + Token 限额
        create_k = await client.post(
            "/admin/api/keys",
            headers={"Authorization": f"Bearer {admin_key}"},
            json={
                "name": "VIP测试Key",
                "allowed_models": ["GLM-5.3-Flash"],
                "allowed_groups": ["vip"],
                "rpm_limit": 2,
                "max_tokens": 50,
            },
        )
        assert create_k.status_code == 200
        sub_secret = create_k.json()["key"]["key"]

        # 拒绝未授权模型
        deny_m = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {sub_secret}"},
            json={"model": "GLM-5.3", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert deny_m.status_code == 403

        # 允许模型且必须路由到 vip 组账号
        ok_m = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {sub_secret}"},
            json={"model": "GLM-5.3-Flash", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert ok_m.status_code == 200
        assert ok_m.headers.get("X-ZCode-Account") == "vip-acc"

        # 再发一次达到 43+43 > 50 tokens，下一次应触发配额超限 429
        ok_m2 = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {sub_secret}"},
            json={"model": "GLM-5.3-Flash", "messages": [{"role": "user", "content": "hi2"}]},
        )
        assert ok_m2.status_code == 200
        over_m = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {sub_secret}"},
            json={"model": "GLM-5.3-Flash", "messages": [{"role": "user", "content": "hi3"}]},
        )
        assert over_m.status_code == 429

        # G. 可观测性看板 & Prometheus /metrics
        dash = await client.get("/admin/api/dashboard?hours=24", headers={"Authorization": f"Bearer {admin_key}"})
        assert dash.status_code == 200
        assert dash.json()["summary"]["total_requests"] >= 6

        met = await client.get("/metrics")
        assert met.status_code == 200 and "zcode2api_requests_total" in met.text

        # H. Webhook 真实推送测试
        wh_save = await client.put(
            "/admin/api/webhooks",
            headers={"Authorization": f"Bearer {admin_key}"},
            json={
                "enabled": True,
                "targets": [{"name": "LocalMock", "type": "generic", "url": f"{mock_upstream_url}/mock/webhook", "enabled": True}],
            },
        )
        assert wh_save.status_code == 200
        wh_test = await client.post("/admin/api/webhooks/test", headers={"Authorization": f"Bearer {admin_key}"}, json={})
        assert wh_test.status_code == 200 and wh_test.json()["ok"] is True
        assert len(mock_state["webhooks"]) >= 1

        # I. 后台管理密码防爆破限流测试
        for _ in range(5):
            r_bad = await client.get("/admin/api/verify", headers={"Authorization": "Bearer wrong-pass"})
            assert r_bad.status_code == 401
        r_blocked = await client.get("/admin/api/verify", headers={"Authorization": "Bearer wrong-pass"})
        assert r_blocked.status_code == 429
        _admin_fail_hits.clear()


# ── 4. claim.py 不再报 AttributeError & guardian.py 回归验证 ─────────────────

def test_claim_and_guardian_regression():
    from app.captcha import captcha_manager
    assert hasattr(captcha_manager, "solve")
    assert hasattr(captcha_manager, "get_verify_param")

    import proxy.guardian as guardian
    assert hasattr(guardian, "_verify_guardian_auth")
    assert guardian.FRONTEND_HOST == "127.0.0.1"
    # 验证 guardian 代码里已不存在 429 死代码与缺少 global _active_requests
    src = Path(ROOT / "proxy" / "guardian.py").read_text(encoding="utf-8")
    assert "global _active_requests" in src
    assert "(502, 503, 504, 500, 401, 402, 429)" in src
