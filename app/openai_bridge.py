"""OpenAI Chat Completions / Responses API 与 Anthropic / ZCode 协议全功能双向适配器。

支持：
- Chat Completions (/v1/chat/completions)：文本、多模态视觉 (Base64 & URL)、
  developer role、tools / tool_choice / tool_calls / tool role、
  thinking / reasoning_content 透传、stop_sequences、stream_options.include_usage。
- Responses API (/v1/responses)：兼容 OpenAI 新版 SDK / Codex CLI 的非流式与流式事件协议。
"""

from __future__ import annotations

import base64
import json
import secrets
import time
from typing import Any, AsyncIterator

import httpx


def _map_stop_reason(stop_reason: str | None) -> str:
    if not stop_reason or stop_reason == "end_turn":
        return "stop"
    if stop_reason == "tool_use":
        return "tool_calls"
    if stop_reason == "max_tokens":
        return "length"
    if stop_reason == "stop_sequence":
        return "stop"
    return stop_reason


def _parse_json_safe(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except Exception:
            return {"raw": raw}
    return {}


def _merge_consecutive_messages(messages: list[dict]) -> list[dict]:
    """Anthropic 要求 user / assistant 严格交替，自动合并相邻同 role 消息。"""
    merged: list[dict] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, list):
            content = [{"type": "text", "text": str(content or "")}]
        if not content:
            content = [{"type": "text", "text": " "}]

        if merged and merged[-1]["role"] == role:
            merged[-1]["content"].extend(content)
        else:
            merged.append({"role": role, "content": list(content)})
    return merged


async def _resolve_image_url_part(url: str, http_client: httpx.AsyncClient | None = None) -> dict | None:
    """将 OpenAI image_url (data URI 或 HTTP/HTTPS URL) 转为 Anthropic image content block。"""
    if not url:
        return None
    if url.startswith("data:image/"):
        header, sep, data = url.partition(";base64,")
        if not sep or not data:
            return None
        media_type = header.replace("data:", "").strip() or "image/jpeg"
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": data,
            },
        }
    if url.startswith(("http://", "https://")):
        # 优先尝试拉取转 base64（ZCode 上游对 base64 兼容性最高），失败时回退为 url source
        try:
            client = http_client
            close_after = False
            if client is None:
                client = httpx.AsyncClient(timeout=12.0, follow_redirects=True)
                close_after = True
            try:
                res = await client.get(url)
                if res.status_code == 200 and len(res.content) <= 10 * 1024 * 1024:
                    ct = (res.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
                    if not ct.startswith("image/"):
                        ct = "image/jpeg"
                    return {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": ct,
                            "data": base64.b64encode(res.content).decode("ascii"),
                        },
                    }
            finally:
                if close_after:
                    await client.aclose()
        except Exception:
            pass
        return {
            "type": "image",
            "source": {
                "type": "url",
                "url": url,
            },
        }
    return None


def _convert_openai_tools(tools: list[dict] | None) -> list[dict]:
    result: list[dict] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            name = fn.get("name")
            if not name:
                continue
            item: dict[str, Any] = {
                "name": name,
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
            if fn.get("description"):
                item["description"] = fn["description"]
            result.append(item)
        elif t.get("name") and ("input_schema" in t or "parameters" in t):
            item = {
                "name": t["name"],
                "input_schema": t.get("input_schema") or t.get("parameters") or {"type": "object", "properties": {}},
            }
            if t.get("description"):
                item["description"] = t["description"]
            result.append(item)
    return result


def _convert_openai_tool_choice(tool_choice: Any) -> dict | None:
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        low = tool_choice.lower()
        if low == "auto":
            return {"type": "auto"}
        if low == "required":
            return {"type": "any"}
        if low == "none":
            return {"type": "none"}
        return None
    if isinstance(tool_choice, dict):
        if tool_choice.get("type") == "function":
            fn = tool_choice.get("function") or {}
            name = fn.get("name") or tool_choice.get("name")
            if name:
                return {"type": "tool", "name": name}
        if tool_choice.get("type") in ("auto", "any", "tool", "none"):
            return tool_choice
    return None


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
                parts.append(str(p.get("text") or ""))
            elif isinstance(p, str):
                parts.append(p)
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def openai_to_anthropic_body(body: dict) -> dict:
    """同步版：将 OpenAI /v1/chat/completions 请求体转换为 Anthropic /v1/messages 格式。"""
    openai_msgs = body.get("messages") or []
    system_prompts: list[str] = []
    anthropic_msgs: list[dict] = []

    for msg in openai_msgs:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")

        if role in ("system", "developer"):
            txt = _extract_text_from_content(content)
            if txt:
                system_prompts.append(txt)
            continue

        if role == "tool":
            tool_call_id = str(msg.get("tool_call_id") or msg.get("id") or f"call_{secrets.token_hex(6)}")
            tool_text = _extract_text_from_content(content)
            anthropic_msgs.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": tool_call_id,
                    "content": tool_text,
                }],
            })
            continue

        if role in ("user", "assistant"):
            parts: list[dict] = []
            if isinstance(content, str):
                if content:
                    parts.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, str):
                        if p:
                            parts.append({"type": "text", "text": p})
                        continue
                    if not isinstance(p, dict):
                        continue
                    ptype = p.get("type")
                    if ptype in ("text", "input_text"):
                        txt = p.get("text", "")
                        if txt:
                            parts.append({"type": "text", "text": txt})
                    elif ptype == "image_url":
                        img_info = p.get("image_url") or {}
                        url = img_info.get("url", "") if isinstance(img_info, dict) else str(img_info)
                        if url.startswith("data:image/"):
                            header, sep, data = url.partition(";base64,")
                            if sep and data:
                                media_type = header.replace("data:", "").strip() or "image/jpeg"
                                parts.append({
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": media_type,
                                        "data": data,
                                    },
                                })
                        elif url.startswith(("http://", "https://")):
                            parts.append({
                                "type": "image",
                                "source": {"type": "url", "url": url},
                            })
                    elif ptype in ("tool_use", "tool_result", "image"):
                        parts.append(p)

            # assistant 的 tool_calls -> Anthropic tool_use blocks
            if role == "assistant" and isinstance(msg.get("tool_calls"), list):
                for tc in msg["tool_calls"]:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    fn_name = fn.get("name") or tc.get("name")
                    if not fn_name:
                        continue
                    parts.append({
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"toolu_{secrets.token_hex(8)}"),
                        "name": fn_name,
                        "input": _parse_json_safe(fn.get("arguments")),
                    })

            if not parts:
                parts.append({"type": "text", "text": " "})
            anthropic_msgs.append({"role": role, "content": parts})

    merged_msgs = _merge_consecutive_messages(anthropic_msgs)
    if not merged_msgs:
        merged_msgs = [{"role": "user", "content": [{"type": "text", "text": " "}]}]

    result: dict[str, Any] = {
        "model": body.get("model", "GLM-5.3"),
        "messages": merged_msgs,
        "stream": bool(body.get("stream", False)),
    }
    if system_prompts:
        result["system"] = "\n\n".join(system_prompts)

    if body.get("max_tokens") is not None:
        result["max_tokens"] = body["max_tokens"]
    elif body.get("max_completion_tokens") is not None:
        result["max_tokens"] = body["max_completion_tokens"]
    else:
        result["max_tokens"] = 4096

    if body.get("temperature") is not None:
        result["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        result["top_p"] = body["top_p"]
    if body.get("stop") is not None:
        stop_val = body["stop"]
        result["stop_sequences"] = [stop_val] if isinstance(stop_val, str) else list(stop_val)

    tools = _convert_openai_tools(body.get("tools"))
    if tools:
        result["tools"] = tools
        tc = _convert_openai_tool_choice(body.get("tool_choice"))
        if tc is not None:
            if tc.get("type") == "none":
                # Anthropic 中通过移除 tools 表达禁止工具调用
                result.pop("tools", None)
            else:
                result["tool_choice"] = tc

    if isinstance(body.get("thinking"), dict):
        result["thinking"] = body["thinking"]
    elif body.get("reasoning_effort"):
        budget_map = {"low": 1024, "medium": 4096, "high": 8192}
        budget = budget_map.get(str(body["reasoning_effort"]).lower(), 4096)
        result["thinking"] = {"type": "enabled", "budget_tokens": budget}

    return result


async def openai_to_anthropic_body_async(body: dict, http_client: httpx.AsyncClient | None = None) -> dict:
    """异步增强版：自动将远程 HTTP(S) image_url 转为上游兼容性更好的 Base64 图片。"""
    converted = openai_to_anthropic_body(body)
    for msg in converted.get("messages") or []:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for idx, part in enumerate(content):
            if (
                isinstance(part, dict)
                and part.get("type") == "image"
                and isinstance(part.get("source"), dict)
                and part["source"].get("type") == "url"
            ):
                resolved = await _resolve_image_url_part(part["source"].get("url", ""), http_client=http_client)
                if resolved:
                    content[idx] = resolved
    return converted


def anthropic_to_openai_response(data: dict, model: str, chat_id: str) -> dict:
    """将 Anthropic JSON 响应转换为 OpenAI /v1/chat/completions 响应格式（含 tool_calls 与 reasoning_content）。"""
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: list[dict] = []

    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(block.get("text", ""))
        elif btype == "thinking":
            thinking_parts.append(block.get("thinking", "") or block.get("text", ""))
        elif btype == "tool_use":
            tool_calls.append({
                "id": str(block.get("id") or f"call_{secrets.token_hex(8)}"),
                "type": "function",
                "function": {
                    "name": block.get("name", ""),
                    "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })

    usage = data.get("usage") or {}
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text_parts) if text_parts or not tool_calls else None,
    }
    if thinking_parts:
        message["reasoning_content"] = "".join(thinking_parts)
    if tool_calls:
        message["tool_calls"] = tool_calls

    finish_reason = _map_stop_reason(data.get("stop_reason"))
    if tool_calls and finish_reason == "stop":
        finish_reason = "tool_calls"

    return {
        "id": chat_id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


def make_openai_chunk(
    chat_id: str,
    model: str,
    delta: dict | None = None,
    delta_text: str | None = None,
    finish_reason: str | None = None,
    usage: dict | None = None,
    choices: list[dict] | None = None,
) -> str:
    """构造 OpenAI SSE 流式 chunk。"""
    if choices is None:
        d: dict[str, Any] = dict(delta) if delta is not None else {}
        if delta_text is not None:
            d["content"] = delta_text
        choices = [
            {
                "index": 0,
                "delta": d,
                "finish_reason": finish_reason,
            }
        ]
    chunk: dict[str, Any] = {
        "id": chat_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": choices,
    }
    if usage is not None:
        chunk["usage"] = usage
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    zh = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    other = len(text) - zh
    return zh + (max(1, int(other / 3.5)) if other > 0 else 0)


async def stream_anthropic_to_openai(
    resp,
    chat_id: str,
    model: str,
    include_usage: bool = False,
    stats: dict[str, int] | None = None,
) -> AsyncIterator[str]:
    """逐行读取 Anthropic SSE 流并转换为 OpenAI 兼容的 SSE chunk 流。

    支持 text_delta、thinking_delta (reasoning_content)、tool_use/input_json_delta、
    以及 stream_options.include_usage。
    """
    buffer = ""
    sent_role = False
    sent_finish = False
    block_to_tool_idx: dict[int, int] = {}
    next_tool_idx = 0
    input_tokens = 0
    output_tokens = 0
    estimated_out = 0

    def _update_stats() -> None:
        if stats is not None:
            stats["input_tokens"] = input_tokens
            stats["output_tokens"] = output_tokens if output_tokens > 0 else estimated_out

    async for chunk in resp.aiter_bytes():
        buffer += chunk.decode("utf-8", "ignore")
        while "\n" in buffer:
            line, _, buffer = buffer.partition("\n")
            line = line.strip()
            if not line.startswith("data:"):
                continue
            raw_data = line[5:].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            try:
                ev = json.loads(raw_data)
            except Exception:
                continue

            etype = ev.get("type")

            if etype == "message_start":
                msg_obj = ev.get("message") or {}
                u = msg_obj.get("usage") or {}
                if u.get("input_tokens"):
                    input_tokens = int(u["input_tokens"])
                    _update_stats()
                if not sent_role:
                    sent_role = True
                    yield make_openai_chunk(chat_id, model, delta={"role": "assistant", "content": ""})

            elif etype == "content_block_start":
                idx = int(ev.get("index", 0))
                cb = ev.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    t_idx = next_tool_idx
                    next_tool_idx += 1
                    block_to_tool_idx[idx] = t_idx
                    if not sent_role:
                        sent_role = True
                        yield make_openai_chunk(chat_id, model, delta={"role": "assistant"})
                    yield make_openai_chunk(
                        chat_id,
                        model,
                        delta={
                            "tool_calls": [{
                                "index": t_idx,
                                "id": str(cb.get("id") or f"call_{secrets.token_hex(8)}"),
                                "type": "function",
                                "function": {
                                    "name": cb.get("name", ""),
                                    "arguments": "",
                                },
                            }]
                        },
                    )

            elif etype == "content_block_delta":
                idx = int(ev.get("index", 0))
                d = ev.get("delta") or {}
                dtype = d.get("type")

                if dtype == "text_delta" or ("text" in d and dtype is None):
                    delta_text = d.get("text", "")
                    if delta_text:
                        if not sent_role:
                            sent_role = True
                            yield make_openai_chunk(chat_id, model, delta={"role": "assistant"})
                        estimated_out += max(1, estimate_tokens(delta_text))
                        _update_stats()
                        yield make_openai_chunk(chat_id, model, delta={"content": delta_text})

                elif dtype == "thinking_delta" or "thinking" in d:
                    thinking_text = d.get("thinking", "")
                    if thinking_text:
                        if not sent_role:
                            sent_role = True
                            yield make_openai_chunk(chat_id, model, delta={"role": "assistant"})
                        estimated_out += max(1, estimate_tokens(thinking_text))
                        _update_stats()
                        yield make_openai_chunk(chat_id, model, delta={"reasoning_content": thinking_text})

                elif dtype == "input_json_delta":
                    partial = d.get("partial_json", "")
                    if partial != "":
                        t_idx = block_to_tool_idx.get(idx, max(0, next_tool_idx - 1))
                        estimated_out += max(1, estimate_tokens(partial))
                        _update_stats()
                        yield make_openai_chunk(
                            chat_id,
                            model,
                            delta={
                                "tool_calls": [{
                                    "index": t_idx,
                                    "function": {"arguments": partial},
                                }]
                            },
                        )

            elif etype == "message_delta":
                u = ev.get("usage") or {}
                if u.get("output_tokens"):
                    output_tokens = int(u["output_tokens"])
                    _update_stats()
                stop_r = (ev.get("delta") or {}).get("stop_reason")
                finish_r = _map_stop_reason(stop_r)
                if next_tool_idx > 0 and finish_r == "stop":
                    finish_r = "tool_calls"
                sent_finish = True
                yield make_openai_chunk(chat_id, model, finish_reason=finish_r)

            elif etype == "error":
                err_msg = (ev.get("error") or {}).get("message") or "上游流式传输错误"
                sent_finish = True
                yield make_openai_chunk(chat_id, model, delta={"content": f"\n\n[错误: {err_msg}]"}, finish_reason="stop")

    if not sent_finish:
        yield make_openai_chunk(chat_id, model, finish_reason="tool_calls" if next_tool_idx > 0 else "stop")

    final_out = output_tokens if output_tokens > 0 else estimated_out
    _update_stats()

    if include_usage:
        yield make_openai_chunk(
            chat_id,
            model,
            choices=[],
            usage={
                "prompt_tokens": input_tokens,
                "completion_tokens": final_out,
                "total_tokens": input_tokens + final_out,
            },
        )

    yield "data: [DONE]\n\n"


# ── OpenAI Responses API (/v1/responses) 适配器 ──────────────────────────────

def responses_to_anthropic_body(body: dict) -> dict:
    """将 OpenAI /v1/responses 请求体转换为 Anthropic /v1/messages 格式。"""
    raw_input = body.get("input")
    messages: list[dict] = []

    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call_output":
                messages.append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}",
                    "content": _extract_text_from_content(item.get("output")),
                })
            elif itype == "function_call":
                messages.append({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}",
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": item.get("arguments", "{}"),
                        },
                    }],
                })
            else:
                role = item.get("role") or "user"
                content = item.get("content")
                if isinstance(content, list):
                    norm_parts = []
                    for p in content:
                        if not isinstance(p, dict):
                            continue
                        pt = p.get("type")
                        if pt in ("input_text", "output_text", "text"):
                            norm_parts.append({"type": "text", "text": p.get("text", "")})
                        elif pt == "input_image":
                            img_url = p.get("image_url") or ""
                            if isinstance(img_url, dict):
                                img_url = img_url.get("url", "")
                            norm_parts.append({"type": "image_url", "image_url": {"url": img_url}})
                        else:
                            norm_parts.append(p)
                    messages.append({"role": role, "content": norm_parts})
                else:
                    messages.append({"role": role, "content": content or ""})

    if body.get("instructions"):
        messages.insert(0, {"role": "system", "content": str(body["instructions"])})

    chat_like: dict[str, Any] = {
        "model": body.get("model", "GLM-5.3"),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }
    if body.get("max_output_tokens") is not None:
        chat_like["max_tokens"] = body["max_output_tokens"]
    if body.get("temperature") is not None:
        chat_like["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        chat_like["top_p"] = body["top_p"]
    if body.get("tools"):
        chat_like["tools"] = body["tools"]
    if body.get("tool_choice") is not None:
        chat_like["tool_choice"] = body["tool_choice"]
    if isinstance(body.get("reasoning"), dict) and body["reasoning"].get("effort"):
        chat_like["reasoning_effort"] = body["reasoning"]["effort"]

    return openai_to_anthropic_body(chat_like)


def anthropic_to_responses_response(data: dict, model: str, resp_id: str) -> dict:
    """将 Anthropic JSON 响应转换为 OpenAI /v1/responses 响应格式。"""
    output: list[dict] = []
    all_text: list[str] = []

    text_content: list[dict] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = block.get("text", "")
            all_text.append(txt)
            text_content.append({"type": "output_text", "text": txt, "annotations": []})
        elif btype == "thinking":
            output.append({
                "id": f"rs_{secrets.token_hex(8)}",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": block.get("thinking", "")}],
            })
        elif btype == "tool_use":
            output.append({
                "id": f"fc_{secrets.token_hex(8)}",
                "type": "function_call",
                "status": "completed",
                "call_id": str(block.get("id") or f"call_{secrets.token_hex(8)}"),
                "name": block.get("name", ""),
                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
            })

    if text_content or not output:
        output.insert(0, {
            "id": f"msg_{secrets.token_hex(8)}",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": text_content or [{"type": "output_text", "text": "", "annotations": []}],
        })

    usage = data.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)

    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": output,
        "output_text": "".join(all_text),
        "usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
        },
    }


async def stream_anthropic_to_responses(
    resp,
    resp_id: str,
    model: str,
    stats: dict[str, int] | None = None,
) -> AsyncIterator[str]:
    """将 Anthropic SSE 流转换为 OpenAI Responses API 标准 SSE 事件流。"""
    created_at = int(time.time())
    msg_item_id = f"msg_{secrets.token_hex(8)}"
    full_text: list[str] = []
    input_tokens = 0
    output_tokens = 0
    estimated_out = 0
    tool_calls: dict[int, dict[str, str]] = {}

    def _sse(event_name: str, payload: dict) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield _sse("response.created", {
        "type": "response.created",
        "response": {
            "id": resp_id,
            "object": "response",
            "created_at": created_at,
            "status": "in_progress",
            "model": model,
            "output": [],
        },
    })

    buffer = ""
    async for chunk in resp.aiter_bytes():
        buffer += chunk.decode("utf-8", "ignore")
        while "\n" in buffer:
            line, _, buffer = buffer.partition("\n")
            line = line.strip()
            if not line.startswith("data:"):
                continue
            raw_data = line[5:].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            try:
                ev = json.loads(raw_data)
            except Exception:
                continue

            etype = ev.get("type")
            if etype == "message_start":
                u = (ev.get("message") or {}).get("usage") or {}
                if u.get("input_tokens"):
                    input_tokens = int(u["input_tokens"])
            elif etype == "content_block_start":
                idx = int(ev.get("index", 0))
                cb = ev.get("content_block") or {}
                if cb.get("type") == "tool_use":
                    fc_id = f"fc_{secrets.token_hex(8)}"
                    tool_calls[idx] = {
                        "item_id": fc_id,
                        "call_id": str(cb.get("id") or f"call_{secrets.token_hex(8)}"),
                        "name": cb.get("name", ""),
                        "arguments": "",
                    }
                    yield _sse("response.output_item.added", {
                        "type": "response.output_item.added",
                        "output_index": idx,
                        "item": {
                            "id": fc_id,
                            "type": "function_call",
                            "status": "in_progress",
                            "call_id": tool_calls[idx]["call_id"],
                            "name": tool_calls[idx]["name"],
                            "arguments": "",
                        },
                    })
            elif etype == "content_block_delta":
                idx = int(ev.get("index", 0))
                d = ev.get("delta") or {}
                dtype = d.get("type")
                if dtype == "text_delta" or ("text" in d and dtype is None):
                    txt = d.get("text", "")
                    if txt:
                        full_text.append(txt)
                        estimated_out += max(1, estimate_tokens(txt))
                        yield _sse("response.output_text.delta", {
                            "type": "response.output_text.delta",
                            "item_id": msg_item_id,
                            "output_index": 0,
                            "content_index": 0,
                            "delta": txt,
                        })
                elif dtype == "input_json_delta":
                    partial = d.get("partial_json", "")
                    if partial and idx in tool_calls:
                        tool_calls[idx]["arguments"] += partial
                        estimated_out += max(1, estimate_tokens(partial))
                        yield _sse("response.function_call_arguments.delta", {
                            "type": "response.function_call_arguments.delta",
                            "item_id": tool_calls[idx]["item_id"],
                            "output_index": idx,
                            "delta": partial,
                        })
            elif etype == "message_delta":
                u = ev.get("usage") or {}
                if u.get("output_tokens"):
                    output_tokens = int(u["output_tokens"])

    joined = "".join(full_text)
    final_out = output_tokens if output_tokens > 0 else estimated_out
    if stats is not None:
        stats["input_tokens"] = input_tokens
        stats["output_tokens"] = final_out

    if joined:
        yield _sse("response.output_text.done", {
            "type": "response.output_text.done",
            "item_id": msg_item_id,
            "output_index": 0,
            "content_index": 0,
            "text": joined,
        })

    output_items: list[dict] = []
    if joined or not tool_calls:
        output_items.append({
            "id": msg_item_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": joined, "annotations": []}],
        })
    for tc in tool_calls.values():
        output_items.append({
            "id": tc["item_id"],
            "type": "function_call",
            "status": "completed",
            "call_id": tc["call_id"],
            "name": tc["name"],
            "arguments": tc["arguments"],
        })

    yield _sse("response.completed", {
        "type": "response.completed",
        "response": {
            "id": resp_id,
            "object": "response",
            "created_at": created_at,
            "status": "completed",
            "model": model,
            "output": output_items,
            "output_text": joined,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": final_out,
                "total_tokens": input_tokens + final_out,
            },
        },
    })
