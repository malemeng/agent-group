"""Lightweight async streaming OpenAI-compatible Chat Completions adapter."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import httpx

from ..models import AdapterHealth, ModelOption
from .base import (
    HarnessAdapter,
    RunRequest,
    RunResult,
    emit_stream,
    snapshot_trace,
    upsert_trace_step,
)


def _to_int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def extract_openai_usage(usage: Any) -> tuple[int | None, int | None, int | None]:
    """Extract (input_tokens, output_tokens, cache_read_tokens) from OpenAI/DeepSeek usage payload."""
    if not isinstance(usage, dict):
        return None, None, None

    in_tok = _to_int_or_none(usage.get("prompt_tokens"))
    if in_tok is None:
        in_tok = _to_int_or_none(usage.get("input_tokens"))

    out_tok = _to_int_or_none(usage.get("completion_tokens"))
    if out_tok is None:
        out_tok = _to_int_or_none(usage.get("output_tokens"))

    cache_read_tok: int | None = None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        cache_read_tok = _to_int_or_none(details.get("cached_tokens"))
    if cache_read_tok is None:
        cache_read_tok = _to_int_or_none(usage.get("prompt_cache_hit_tokens"))
    if cache_read_tok is None:
        cache_read_tok = _to_int_or_none(usage.get("cache_read_input_tokens"))
    if cache_read_tok is None:
        cache_read_tok = _to_int_or_none(usage.get("cache_read_tokens"))

    return in_tok, out_tok, cache_read_tok


def _build_endpoint_url(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _build_messages(req: RunRequest) -> list[dict[str, str]]:
    """Build byte-stable message array: [system] + append-only history + user turn."""
    messages: list[dict[str, str]] = []
    if req.static_system_prompt:
        messages.append({"role": "system", "content": req.static_system_prompt})
    for msg in req.history_messages:
        if isinstance(msg, dict) and msg.get("role") and msg.get("content") is not None:
            messages.append({"role": str(msg["role"]), "content": str(msg["content"])})
    messages.append({"role": "user", "content": req.prompt})
    return messages


def _format_http_error(status_code: int, body_text: str) -> str:
    detail = ""
    raw = (body_text or "").strip()
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                err = obj.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("code") or err)
                elif err:
                    detail = str(err)
                elif obj.get("message"):
                    detail = str(obj["message"])
        except json.JSONDecodeError:
            detail = raw
    if not detail:
        detail = raw
    detail = " ".join(detail.split())[:260]
    if detail:
        return f"API 请求失败 (HTTP {status_code}): {detail}"
    return f"API 请求失败 (HTTP {status_code})"


_DEFAULT_MODEL_PRESETS: tuple[ModelOption, ...] = (
    ModelOption(id="deepseek-chat", label="DeepSeek V3 (deepseek-chat)", source="preset", group="DeepSeek API"),
    ModelOption(id="deepseek-reasoner", label="DeepSeek R1 (deepseek-reasoner)", source="preset", group="DeepSeek API"),
    ModelOption(id="Qwen/Qwen2.5-72B-Instruct", label="Qwen2.5 72B Instruct", source="preset", group="SiliconFlow"),
    ModelOption(id="gpt-4o-mini", label="GPT-4o mini", source="preset", group="OpenAI"),
    ModelOption(id="gpt-4.1-mini", label="GPT-4.1 mini", source="preset", group="OpenAI"),
)


class OpenAICompatAdapter(HarnessAdapter):
    """Streaming OpenAI-compatible Chat Completions adapter (DeepSeek / SiliconFlow / Ollama / vLLM)."""

    harness = "openai_compat"
    supports_native_images = False
    supports_session_resume = False

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def probe(self) -> AdapterHealth:
        return AdapterHealth(
            harness=self.harness,
            available=True,
            mode="cli_worker",
            detail="OpenAI 兼容 API（支持 DeepSeek / SiliconFlow / Ollama / vLLM 等）",
            models=list(_DEFAULT_MODEL_PRESETS),
        )

    async def run(self, req: RunRequest) -> RunResult:
        t0 = time.monotonic()
        trace: list[dict[str, Any]] = []

        if req.cancel_event is not None and req.cancel_event.is_set():
            return RunResult(
                ok=False,
                cancelled=True,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error_summary="任务已取消",
                trace=snapshot_trace(trace),
            )

        raw_base = (req.api_base or os.environ.get("OPENAI_API_BASE") or "").strip()
        if not raw_base:
            return RunResult(
                ok=False,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error_summary="未配置 api_base（例如 https://api.deepseek.com/v1 或 http://localhost:11434/v1）",
                trace=snapshot_trace(trace),
            )

        url = _build_endpoint_url(raw_base)
        key_env_name = (req.api_key_env or "OPENAI_API_KEY").strip() or "OPENAI_API_KEY"
        key_state = getattr(req, "vault_api_key_state", "legacy") or "legacy"
        if key_state == "denied":
            return RunResult(
                ok=False,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error_summary="凭证授权失败：vault 绑定校验未通过，已拒绝回退宿主环境变量（"
                              + (getattr(req, "vault_api_key_error", "") or "未授权") + "）",
                trace=snapshot_trace(trace),
            )
        if key_state == "ok":
            api_key = (getattr(req, "vault_api_key", None) or "").strip()
            if not api_key:
                return RunResult(
                    ok=False,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    error_summary="凭证授权失败：vault 凭据为空",
                    trace=snapshot_trace(trace),
                )
        else:
            # Legacy mode: no vault entry for this key name -> host env compatibility.
            api_key = (os.environ.get(key_env_name) or "").strip()

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        messages = _build_messages(req)
        model_name = (req.model or "gpt-4o-mini").strip()
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        upsert_trace_step(
            trace,
            step_id="oai-connect",
            kind="status",
            title="连接 OpenAI 兼容 API",
            detail=f"{model_name} @ {raw_base}",
            status="running",
        )
        await emit_stream(
            req.on_stream,
            {
                "phase": "请求模型中…",
                "text_delta": "",
                "draft_text": "",
                "trace": snapshot_trace(trace),
            },
        )

        text_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        in_tok: int | None = None
        out_tok: int | None = None
        cache_read_tok: int | None = None
        raw_lines: list[str] = []
        cancelled = False

        def _merge_usage(usage_obj: Any) -> None:
            nonlocal in_tok, out_tok, cache_read_tok
            u_in, u_out, u_cache = extract_openai_usage(usage_obj)
            if u_in is not None:
                in_tok = u_in
            if u_out is not None:
                out_tok = u_out
            if u_cache is not None:
                cache_read_tok = u_cache

        def _apply_json_response(obj: dict[str, Any]) -> None:
            _merge_usage(obj.get("usage"))
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                c0 = choices[0]
                if isinstance(c0, dict):
                    msg = c0.get("message")
                    if isinstance(msg, dict):
                        r_txt = msg.get("reasoning_content")
                        if r_txt:
                            reasoning_chunks.append(str(r_txt))
                        content = msg.get("content")
                        if isinstance(content, str) and content:
                            text_chunks.append(content)
                        elif isinstance(content, list):
                            for part in content:
                                if isinstance(part, dict) and part.get("text"):
                                    text_chunks.append(str(part["text"]))

        timeout = httpx.Timeout(timeout=float(req.timeout_sec), connect=min(20.0, float(req.timeout_sec)))
        client_kwargs: dict[str, Any] = {"timeout": timeout}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        err_body = (await resp.aread()).decode("utf-8", errors="replace")
                        upsert_trace_step(
                            trace,
                            step_id="oai-connect",
                            kind="error",
                            title=f"HTTP {resp.status_code}",
                            detail=_format_http_error(resp.status_code, err_body),
                            status="error",
                            duration_ms=int((time.monotonic() - t0) * 1000),
                        )
                        return RunResult(
                            ok=False,
                            stderr_text=err_body[-4000:],
                            duration_ms=int((time.monotonic() - t0) * 1000),
                            error_summary=_format_http_error(resp.status_code, err_body),
                            trace=snapshot_trace(trace),
                        )

                    upsert_trace_step(
                        trace,
                        step_id="oai-connect",
                        kind="status",
                        title="已连接 API",
                        detail=f"{model_name} @ {raw_base}",
                        status="done",
                        duration_ms=int((time.monotonic() - t0) * 1000),
                    )

                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in content_type:
                        raw_body = (await resp.aread()).decode("utf-8", errors="replace")
                        raw_lines.append(raw_body[:16000])
                        stripped = raw_body.strip()
                        parsed_non_stream = False
                        if stripped.startswith("{"):
                            try:
                                obj = json.loads(stripped)
                                if isinstance(obj, dict):
                                    _apply_json_response(obj)
                                    parsed_non_stream = True
                            except json.JSONDecodeError:
                                parsed_non_stream = False
                        if not parsed_non_stream and "data:" in stripped:
                            # Some proxies omit text/event-stream header while still sending SSE frames.
                            for line in stripped.splitlines():
                                s = line.strip()
                                if not s.startswith("data:"):
                                    continue
                                data_str = s[5:].strip()
                                if not data_str or data_str == "[DONE]":
                                    continue
                                try:
                                    chunk = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue
                                if not isinstance(chunk, dict):
                                    continue
                                _merge_usage(chunk.get("usage"))
                                choices = chunk.get("choices")
                                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                                    delta_obj = choices[0].get("delta") or choices[0].get("message") or {}
                                    if isinstance(delta_obj, dict):
                                        if delta_obj.get("reasoning_content"):
                                            reasoning_chunks.append(str(delta_obj["reasoning_content"]))
                                        d_txt = delta_obj.get("content")
                                        if d_txt:
                                            text_chunks.append(str(d_txt))
                        if reasoning_chunks:
                            upsert_trace_step(
                                trace,
                                step_id="oai-thinking",
                                kind="thinking",
                                title="思考",
                                detail="".join(reasoning_chunks),
                                status="done",
                            )
                        draft = "".join(text_chunks)
                        if draft:
                            await emit_stream(
                                req.on_stream,
                                {
                                    "phase": "生成中…",
                                    "text_delta": draft,
                                    "draft_text": draft,
                                    "trace": snapshot_trace(trace),
                                },
                            )
                    else:
                        thinking_started = False
                        async for line in resp.aiter_lines():
                            if req.cancel_event is not None and req.cancel_event.is_set():
                                cancelled = True
                                break
                            s = line.strip()
                            if not s or s.startswith(":"):
                                continue
                            if not s.startswith("data:"):
                                continue
                            data_str = s[5:].strip()
                            if data_str == "[DONE]":
                                break
                            if not data_str:
                                continue
                            if len(raw_lines) < 50:
                                raw_lines.append(s[:500])
                            try:
                                chunk = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(chunk, dict):
                                continue

                            _merge_usage(chunk.get("usage"))

                            choices = chunk.get("choices")
                            if not isinstance(choices, list) or not choices:
                                continue
                            c0 = choices[0]
                            if not isinstance(c0, dict):
                                continue
                            delta_obj = c0.get("delta")
                            if not isinstance(delta_obj, dict):
                                continue

                            r_delta = delta_obj.get("reasoning_content")
                            if r_delta:
                                thinking_started = True
                                reasoning_chunks.append(str(r_delta))
                                upsert_trace_step(
                                    trace,
                                    step_id="oai-thinking",
                                    kind="thinking",
                                    title="思考",
                                    detail="".join(reasoning_chunks),
                                    status="running",
                                )
                                await emit_stream(
                                    req.on_stream,
                                    {
                                        "phase": "思考中…",
                                        "text_delta": "",
                                        "draft_text": "".join(text_chunks),
                                        "trace": snapshot_trace(trace),
                                    },
                                )

                            c_delta = delta_obj.get("content")
                            if c_delta:
                                if thinking_started:
                                    thinking_started = False
                                    upsert_trace_step(
                                        trace,
                                        step_id="oai-thinking",
                                        kind="thinking",
                                        title="思考",
                                        detail="".join(reasoning_chunks),
                                        status="done",
                                    )
                                delta_s = str(c_delta)
                                text_chunks.append(delta_s)
                                await emit_stream(
                                    req.on_stream,
                                    {
                                        "phase": "生成中…",
                                        "text_delta": delta_s,
                                        "draft_text": "".join(text_chunks),
                                        "trace": snapshot_trace(trace),
                                    },
                                )
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            return RunResult(
                ok=False,
                timed_out=True,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error_summary=f"执行超时（>{req.timeout_sec}s）",
                trace=snapshot_trace(trace),
            )
        except httpx.HTTPError as exc:
            return RunResult(
                ok=False,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error_summary=f"API 网络错误: {type(exc).__name__}: {exc}",
                trace=snapshot_trace(trace),
            )

        duration_ms = int((time.monotonic() - t0) * 1000)
        if cancelled:
            return RunResult(
                ok=False,
                cancelled=True,
                stdout_text="\n".join(raw_lines)[-8000:],
                duration_ms=duration_ms,
                error_summary="任务已取消",
                trace=snapshot_trace(trace),
            )

        reply = "".join(text_chunks).strip()
        if not reply:
            return RunResult(
                ok=False,
                stdout_text="\n".join(raw_lines)[-8000:],
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cache_read_tok,
                duration_ms=duration_ms,
                error_summary="OpenAI 兼容 API 执行完成但未返回有效文本",
                trace=snapshot_trace(trace),
            )

        return RunResult(
            ok=True,
            text=reply,
            session_id=None,
            stdout_text="\n".join(raw_lines)[-8000:],
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cache_read_tok,
            duration_ms=duration_ms,
            trace=snapshot_trace(trace),
        )
