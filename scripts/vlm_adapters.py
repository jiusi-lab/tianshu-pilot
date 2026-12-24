#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Native Multi-Model VLM Wire Adapters (`vlm_adapters.py`, v1.0.0) — Zero External SDKs.

Supports four wire protocols over Python stdlib HTTP/TLS:
  1. `openai_compat`    — OpenAI / DeepSeek / Qwen / Ollama `/v1/chat/completions`
  2. `anthropic`        — Native Anthropic Messages API `/v1/messages` (`x-api-key`, `anthropic-version`)
  3. `openai_responses` — Native OpenAI Responses API `/v1/responses` (`instructions` + `input_image`)
  4. `gemini_rest`      — Native Google Gemini `generateContent` / `streamGenerateContent?alt=sse`

Also provides unified SSE delta extraction and non-streaming text extraction used by both
`stream_copilot.py` (NDJSON action streaming) and `jev_safety_gate.py` (structured L2 deciders).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Dict, Iterable, Iterator, Optional, Tuple
from urllib.parse import urlsplit

SUPPORTED_PROTOCOLS = ("openai_compat", "anthropic", "openai_responses", "gemini_rest")
SUBSCRIPTION_CLI_BACKENDS = ("claude_cli", "codex_cli")
ANTHROPIC_API_VERSION = "2023-06-01"


def detect_vlm_protocol(endpoint: str, backend: str = "auto", model: str = "") -> str:
    """Resolve effective wire protocol from explicit `backend` or endpoint URL signature."""
    b = (backend or "auto").strip().lower()
    if b in ("claude_cli", "claude-cli", "claude_code"):
        return "claude_cli"
    if b in ("codex_cli", "codex-cli", "chatgpt_cli"):
        return "codex_cli"
    if b in ("anthropic", "anthropic_messages", "claude"):
        return "anthropic"
    if b in ("openai_responses", "responses"):
        return "openai_responses"
    if b in ("gemini_rest", "gemini", "google_gemini"):
        return "gemini_rest"

    ep = (endpoint or "").strip().lower()
    parsed = urlsplit(ep)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/").lower()

    if "api.anthropic.com" in host or path.endswith("/v1/messages") or path == "/messages":
        return "anthropic"
    if path.endswith("/v1/responses") or path == "/responses":
        return "openai_responses"
    if (
        "generativelanguage.googleapis.com" in host
        or ":generatecontent" in path
        or ":streamgeneratecontent" in path
    ):
        return "gemini_rest"

    if b == "openai_compat":
        return "openai_compat"
    m_low = (model or "").strip().lower()
    if not ep and m_low.startswith("claude"):
        return "anthropic"
    return "openai_compat"


def normalize_provider_endpoint(
    endpoint: str,
    protocol: str,
    *,
    model: str = "",
    stream: bool = True,
) -> str:
    """Normalize a base URL or full endpoint URL for the target native wire protocol."""
    ep = (endpoint or "").strip().rstrip("/")
    proto = (protocol or "openai_compat").strip().lower()

    if proto == "anthropic":
        if not ep:
            return "https://api.anthropic.com/v1/messages"
        if ep.endswith("/v1/messages") or ep.endswith("/messages"):
            return ep
        if ep.endswith("/v1"):
            return ep + "/messages"
        return ep + "/v1/messages"

    if proto == "openai_responses":
        if not ep:
            return "https://api.openai.com/v1/responses"
        if ep.endswith("/v1/responses") or ep.endswith("/responses"):
            return ep
        if ep.endswith("/v1"):
            return ep + "/responses"
        return ep + "/v1/responses"

    if proto == "gemini_rest":
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        mdl = (model or "gemini-2.5-flash").strip()
        if mdl.startswith("models/"):
            mdl = mdl[len("models/"):]
        if not ep:
            return f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:{action}"
        if ":generatecontent" in ep.lower() or ":streamgeneratecontent" in ep.lower():
            if stream and "alt=sse" not in ep.lower() and ":streamgeneratecontent" in ep.lower():
                sep = "&" if "?" in ep else "?"
                return f"{ep}{sep}alt=sse"
            return ep
        if ep.endswith("/v1beta") or ep.endswith("/v1"):
            return f"{ep}/models/{mdl}:{action}"
        return f"{ep}/v1beta/models/{mdl}:{action}"

    # Default: openai_compat
    if not ep:
        return "https://api.openai.com/v1/chat/completions"
    if ep.endswith("/chat/completions"):
        return ep
    if ep.endswith("/models"):
        return ep[:-len("/models")] + "/chat/completions"
    if ep.endswith("/v1"):
        return ep + "/chat/completions"
    return ep + "/v1/chat/completions"


def build_native_vlm_request(
    *,
    protocol: str,
    endpoint: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_text: str,
    image_b64: str = "",
    image_mime: str = "image/jpeg",
    stream: bool = True,
    max_tokens: int = 512,
    temperature: float = 0.1,
) -> Tuple[str, Dict[str, str], bytes]:
    """Build `(target_url, headers, body_bytes)` for any supported native VLM wire protocol."""
    proto = (protocol or "openai_compat").strip().lower()
    url = normalize_provider_endpoint(endpoint, proto, model=model, stream=stream)
    key = (api_key or "").strip()

    if proto == "anthropic":
        content_blocks = []
        if image_b64:
            content_blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image_mime or "image/jpeg",
                    "data": image_b64,
                },
            })
        content_blocks.append({"type": "text", "text": user_text})
        payload: Dict[str, Any] = {
            "model": model or "claude-sonnet-4-5",
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "system": system_prompt,
            "stream": bool(stream),
            "messages": [{"role": "user", "content": content_blocks}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_API_VERSION,
        }
        if stream:
            headers["Accept"] = "text/event-stream"
        return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    if proto == "openai_responses":
        content_parts = [{"type": "input_text", "text": user_text}]
        if image_b64:
            content_parts.append({
                "type": "input_image",
                "image_url": f"data:{image_mime or 'image/jpeg'};base64,{image_b64}",
            })
        payload = {
            "model": model or "gpt-5.4-mini",
            "instructions": system_prompt,
            "stream": bool(stream),
            "max_output_tokens": int(max_tokens),
            "input": [{"role": "user", "content": content_parts}],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        if stream:
            headers["Accept"] = "text/event-stream"
        return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    if proto == "gemini_rest":
        parts = []
        if image_b64:
            parts.append({
                "inlineData": {
                    "mimeType": image_mime or "image/jpeg",
                    "data": image_b64,
                }
            })
        parts.append({"text": user_text})
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "generationConfig": {
                "temperature": float(temperature),
                "maxOutputTokens": int(max_tokens),
            },
            "contents": [{"role": "user", "parts": parts}],
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key,
        }
        if stream:
            headers["Accept"] = "text/event-stream"
        return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    # Default: openai_compat
    if image_b64:
        u_content: Any = [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": f"data:{image_mime or 'image/jpeg'};base64,{image_b64}"}},
        ]
    else:
        u_content = user_text
    payload = {
        "model": model,
        "stream": bool(stream),
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": u_content},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    if stream:
        headers["Accept"] = "text/event-stream"
    return url, headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")


def iter_sse_text_deltas(protocol: str, raw_lines: Iterable[Any]) -> Iterator[str]:
    """Yield streamed text deltas from SSE byte/string lines for any supported native protocol."""
    proto = (protocol or "openai_compat").strip().lower()
    for raw in raw_lines:
        if isinstance(raw, (bytes, bytearray)):
            line = raw.decode("utf-8", errors="replace").strip()
        else:
            line = str(raw).strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            if data_str == "[DONE]":
                break
            continue
        try:
            ev = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue

        if proto == "anthropic":
            ev_type = ev.get("type")
            if ev_type == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    yield str(delta["text"])
            elif ev_type == "message_stop":
                break
        elif proto == "openai_responses":
            ev_type = ev.get("type")
            if ev_type == "response.output_text.delta" and ev.get("delta"):
                yield str(ev["delta"])
            elif ev_type in ("response.completed", "response.done"):
                break
        elif proto == "gemini_rest":
            for cand in ev.get("candidates") or []:
                content = cand.get("content") or {}
                for part in content.get("parts") or []:
                    if isinstance(part, dict) and part.get("text"):
                        yield str(part["text"])
        else:
            choices = ev.get("choices") or []
            if choices:
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    yield str(delta)


def extract_nonstream_text(protocol: str, resp_obj: Dict[str, Any]) -> str:
    """Extract assistant text content from a non-streaming JSON response for any supported protocol."""
    proto = (protocol or "openai_compat").strip().lower()
    if not isinstance(resp_obj, dict):
        return ""

    if proto == "anthropic":
        out = []
        for blk in resp_obj.get("content") or []:
            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                out.append(str(blk["text"]))
        return "".join(out).strip()

    if proto == "openai_responses":
        if isinstance(resp_obj.get("output_text"), str) and resp_obj["output_text"].strip():
            return resp_obj["output_text"].strip()
        out = []
        for item in resp_obj.get("output") or []:
            if isinstance(item, dict):
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("text"):
                        out.append(str(part["text"]))
        return "".join(out).strip()

    if proto == "gemini_rest":
        out = []
        for cand in resp_obj.get("candidates") or []:
            content = cand.get("content") or {}
            for part in content.get("parts") or []:
                if isinstance(part, dict) and part.get("text"):
                    out.append(str(part["text"]))
        return "".join(out).strip()

    # Default: openai_compat
    choices = resp_obj.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg.get("content"), str):
            return msg["content"].strip()
    return ""


def probe_subscription_cli_backends() -> Dict[str, Any]:
    """Check whether key-free subscription CLIs (`claude`, `codex`) are installed on PATH."""
    claude_bin = shutil.which("claude") or ""
    codex_bin = shutil.which("codex") or ""
    return {
        "claude_cli": {"available": bool(claude_bin), "binary": claude_bin},
        "codex_cli": {"available": bool(codex_bin), "binary": codex_bin},
    }


def call_subscription_cli_planner(
    protocol: str,
    *,
    system_prompt: str,
    user_text: str,
    model: str = "",
    timeout_sec: float = 45.0,
) -> Tuple[str, str]:
    """Key-free subscription CLI bridge (`claude_cli` / `codex_cli`), zero external SDKs.

    Passes prompts via stdin (`shell=False`) so users with an existing Claude Code or
    ChatGPT Codex subscription can drive Tianshu without configuring an API key.
    Returns `(assistant_text, error_message)`.
    """
    proto = (protocol or "").strip().lower()
    if proto not in SUBSCRIPTION_CLI_BACKENDS:
        return "", f"unsupported_subscription_cli:{proto}"

    exe_name = "claude" if proto == "claude_cli" else "codex"
    exe_path = shutil.which(exe_name)
    if not exe_path:
        return "", f"ENV_CLI_NOT_INSTALLED: 未检测到 `{exe_name}` CLI，请先安装并登录订阅账号或改用 API Key 协议"

    combined_prompt = (
        f"[SYSTEM INSTRUCTIONS]\n{system_prompt.strip()}\n\n"
        f"[USER TASK & LIVE OBSERVATION]\n{user_text.strip()}\n"
    )
    if proto == "claude_cli":
        argv = [exe_path, "-p", "--output-format", "text"]
        if (model or "").strip():
            argv.extend(["--model", model.strip()])
    else:
        argv = [exe_path, "exec", "--skip-git-repo-check", "-"]
        if (model or "").strip():
            argv.extend(["--model", model.strip()])

    try:
        proc = subprocess.run(
            argv,
            input=combined_prompt,
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout_sec)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "", f"ENV_CLI_TIMEOUT: `{exe_name}` 订阅桥接调用超时 ({timeout_sec}s)"
    except Exception as exc:
        return "", f"ENV_CLI_EXEC_ERROR: {type(exc).__name__}: {str(exc)[:140]}"

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = (err or out or f"rc={proc.returncode}")[:220]
        return "", f"ENV_CLI_FAILED ({exe_name} rc={proc.returncode}): {detail}"
    if not out:
        return "", f"ENV_CLI_EMPTY: `{exe_name}` 返回内容为空"
    return out, ""
