"""LLM routing for Ember — local Ollama, or a cloud API.

Two providers (settings key ``llm_provider``):
  - "local" — local Ollama (http://host:11434), no key
  - "api"   — a cloud API chosen by ``llm_api_provider`` (Ollama Cloud,
              OpenAI, OpenRouter, Mistral, Groq, Anthropic, Gemini)

Stdlib-only for the API path (urllib); the `ollama` client for local/cloud
Ollama. The API key is never logged and never returned by the settings API.
"""
from __future__ import annotations

import json
import os
import urllib.request
import urllib.error

PROVIDER_LOCAL = "local"
PROVIDER_API = "api"
VALID_PROVIDERS = (PROVIDER_LOCAL, PROVIDER_API)

DEFAULT_LOCAL_MODEL = "qwen3:8b-q8_0"
OLLAMA_CLOUD_HOST = "https://ollama.com"

REQUEST_TIMEOUT = 120

# Cloud API providers. "format" tells us which wire protocol to speak.
# "ollama" = ollama.com cloud (Bearer key, plain model tag, no :cloud suffix).
# "openai" = OpenAI-compatible /v1/chat/completions (full tool-calling).
# "anthropic" / "gemini" = native, chat-only (route through OpenRouter for
# tool-calling on those).
API_PROVIDERS = {
    "ollama": {
        "label": "Ollama Cloud",
        "base_url": OLLAMA_CLOUD_HOST,
        "format": "ollama",
        # Vision + tool-calling verified 2026-09-16 against a live camera
        # snapshot (64x64 colour test + real Reolink frame). gpt-oss:120b does
        # NOT accept image input; minimax-m3 misread the colour test.
        "models": ["deepseek-v4.1-flash", "glm-5.3-flash", "gemma4:31b",
                   "qwen3.5:397b", "kimi-k3"],
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "format": "openai",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
    },
    "openrouter": {
        "label": "OpenRouter (multi-provider)",
        "base_url": "https://openrouter.ai/api/v1",
        "format": "openai",
        "models": ["anthropic/claude-sonnet-4", "openai/gpt-4o-mini", "google/gemini-2.0-flash-001"],
    },
    "mistral": {
        "label": "Mistral AI",
        "base_url": "https://api.mistral.ai/v1",
        "format": "openai",
        "models": ["mistral-large-latest", "mistral-small-latest"],
    },
    "groq": {
        "label": "Groq (fast inference)",
        "base_url": "https://api.groq.com/openai/v1",
        "format": "openai",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
    },
    "anthropic": {
        "label": "Anthropic (Claude)",
        "base_url": "https://api.anthropic.com/v1",
        "format": "anthropic",
        "models": ["claude-sonnet-4-20250514", "claude-haiku-4-20250414"],
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "format": "gemini",
        "models": ["gemini-2.0-flash", "gemini-1.5-pro"],
    },
}


class ToolCall:
    """A normalized tool call, provider-agnostic."""

    def __init__(self, id, name, arguments):
        self.id = id or ""
        self.name = name
        self.arguments = arguments if isinstance(arguments, dict) else {}


class ChatResult:
    def __init__(self, content, tool_calls=None, model=""):
        self.content = content or ""
        self.tool_calls = tool_calls or []
        self.model = model


def _resolve_key(settings):
    return (
        (settings.get("llm_api_key") or "").strip()
        or os.environ.get("OLLAMA_API_KEY", "").strip()
        or os.environ.get("LLM_API_KEY", "").strip()
    )


def _api_provider(settings):
    """Resolve the API provider entry (for provider == "api")."""
    name = (settings.get("llm_api_provider") or "ollama").strip()
    return API_PROVIDERS.get(name) or API_PROVIDERS["ollama"]


def _default_model(provider, settings):
    if provider == PROVIDER_API:
        entry = _api_provider(settings)
        return (entry.get("models") or [""])[0]
    return DEFAULT_LOCAL_MODEL


def _ollama_client(host, key, timeout=None):
    from ollama import Client
    headers = {"Authorization": "Bearer " + key} if key else None
    if timeout is not None:
        try:
            return Client(host=host, headers=headers, timeout=timeout)
        except TypeError:
            pass
    return Client(host=host, headers=headers)


def _local_ollama_hosts():
    primary = os.environ.get("OLLAMA_HOST", "http://localhost:11434").strip()
    raw_fallbacks = os.environ.get("OLLAMA_FALLBACK_HOST", "")
    hosts = []
    for candidate in [primary] + raw_fallbacks.split(","):
        h = candidate.strip().rstrip("/")
        if h and h not in hosts:
            hosts.append(h)
    return hosts or ["http://localhost:11434"]


def _is_connection_error(exc):
    if isinstance(exc, (OSError, ConnectionError, TimeoutError)):
        return True
    name = type(exc).__name__
    msg = str(exc)
    markers = (
        "Failed to connect to Ollama",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "Network is unreachable",
        "No route to host",
        "Connection refused",
        "Connection reset",
    )
    return any(m in name or m in msg for m in markers)


def _chat_ollama(messages, model, host, key, tools, options, timeout=None):
    client = _ollama_client(host, key, timeout=timeout)
    kwargs = {"model": model, "messages": messages}
    if tools:
        kwargs["tools"] = tools
    # num_ctx applies to both local and cloud Ollama (cloud accepts it too).
    if options:
        kwargs["options"] = options
    resp = client.chat(**kwargs)
    msg = resp.message
    tool_calls = []
    for tc in getattr(msg, "tool_calls", None) or []:
        fn = tc.function
        args = fn.arguments
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        tool_calls.append(ToolCall(getattr(tc, "id", ""), fn.name, args))
    return ChatResult(msg.content, tool_calls, getattr(resp, "model", "") or model)


def _chat_openai(messages, model, base_url, key, tools):
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions" if url.endswith("/v1") else "/v1/chat/completions"
    payload = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
        body = json.loads(r.read().decode())
    choice = (body.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    tool_calls = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments") or "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        tool_calls.append(ToolCall(tc.get("id", ""), fn.get("name", ""), args))
    return ChatResult(content, tool_calls, body.get("model", model))


def _chat_anthropic(messages, model, key):
    system = ""
    anthropic_msgs = []
    for m in messages:
        role = m.get("role")
        content = m.get("content") or ""
        if role == "system":
            system += content + "\n"
        elif role in ("user", "assistant"):
            anthropic_msgs.append({"role": role, "content": content})
    payload = {"model": model, "max_tokens": 1024, "messages": anthropic_msgs}
    if system.strip():
        payload["system"] = system.strip()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
        body = json.loads(r.read().decode())
    content = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
    return ChatResult(content, [], body.get("model", model))


def _chat_gemini(messages, model, key):
    contents = []
    system = ""
    for m in messages:
        role = m.get("role")
        text = m.get("content") or ""
        if role == "system":
            system += text + "\n"
        elif role == "user":
            contents.append({"role": "user", "parts": [{"text": text}]})
        elif role == "assistant":
            contents.append({"role": "model", "parts": [{"text": text}]})
    payload = {"contents": contents}
    if system.strip():
        payload["systemInstruction"] = {"parts": [{"text": system.strip()}]}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
        body = json.loads(r.read().decode())
    parts = (body.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    content = "".join(p.get("text", "") for p in parts)
    return ChatResult(content, [], model)


def chat(messages, *, settings, tools=None, options=None):
    """Route a chat request to the configured provider.

    Returns a ChatResult with .content and .tool_calls (list of ToolCall).
    """
    provider = (settings.get("llm_provider") or PROVIDER_LOCAL).strip()
    if provider not in VALID_PROVIDERS:
        provider = PROVIDER_LOCAL
    model = (settings.get("llm_model") or "").strip() or _default_model(provider, settings)
    key = _resolve_key(settings)

    # Context window: caller may pass options; otherwise use the configured
    # llm_num_ctx (default 32768). Applies to local and cloud Ollama alike.
    if options is None:
        num_ctx = settings.get("llm_num_ctx") or 32768
        options = {"num_ctx": int(num_ctx)}

    if provider == PROVIDER_LOCAL:
        hosts = _local_ollama_hosts()
        timeout = None
        if len(hosts) > 1:
            try:
                import httpx
                timeout = httpx.Timeout(REQUEST_TIMEOUT, connect=5.0)
            except Exception:
                timeout = 5.0
        last_err = None
        for idx, host in enumerate(hosts):
            try:
                return _chat_ollama(messages, model, host, key, tools, options, timeout=timeout)
            except Exception as exc:
                if _is_connection_error(exc) and idx < len(hosts) - 1:
                    last_err = exc
                    print(f"[llm] primary host {host} unreachable, trying fallback...", flush=True)
                    continue
                raise
        if last_err is not None:
            raise last_err

    # provider == "api"
    entry = _api_provider(settings)
    fmt = entry["format"]
    base_url = (settings.get("llm_base_url") or "").strip() or entry["base_url"]
    if fmt == "ollama":
        return _chat_ollama(messages, model, base_url, key, tools, options)
    if fmt == "anthropic":
        return _chat_anthropic(messages, model, key)
    if fmt == "gemini":
        return _chat_gemini(messages, model, key)
    return _chat_openai(messages, model, base_url, key, tools)


def tool_format(settings):
    """Return the tool-calling wire format for the configured provider.

    "ollama" uses `tool_name` on tool results and bare `function` on
    assistant tool_calls; "openai" uses `tool_call_id` and `id`+`type`.
    """
    provider = (settings.get("llm_provider") or PROVIDER_LOCAL).strip()
    if provider == PROVIDER_LOCAL:
        return "ollama"
    entry = _api_provider(settings)
    return "ollama" if entry["format"] == "ollama" else "openai"


def assistant_message(content, tool_calls, fmt):
    """Build the assistant-turn message dict for the given tool format.

    The ollama python client validates this payload with pydantic and requires
    `arguments` to be a DICT, not a JSON string (passing a string raises
    ValidationError and kills every tool call). The OpenAI wire format wants a
    JSON string instead, so only that branch stringifies.
    """
    if fmt == "ollama":
        # Ollama Python client expects arguments as dict, not JSON string
        return {
            "role": "assistant",
            "content": content or "",
            "tool_calls": [
                {"function": {"name": tc.name,
                              "arguments": dict(tc.arguments or {})}}
                for tc in tool_calls
            ],
        }
    return {
        "role": "assistant",
        "content": content or None,
        "tool_calls": [
            {"id": tc.id, "type": "function",
             "function": {"name": tc.name,
                          "arguments": json.dumps(tc.arguments or {})}}
            for tc in tool_calls
        ],
    }


def user_message(content, images=None):
    """Build a user message, optionally carrying images for a vision model.

    `images` is a list of base64-encoded JPEG/PNG strings (no data: prefix).
    Ollama accepts `images` directly on the message. OpenAI-compatible
    endpoints expect the content to be a parts array, which _chat_openai
    converts when it sees `images` on a message.
    """
    msg = {"role": "user", "content": content or ""}
    if images:
        msg["images"] = list(images)
    return msg


def tool_result_message(tool_call, result, fmt):
    """Build the tool-result message dict for the given tool format."""
    if fmt == "ollama":
        return {"role": "tool", "content": str(result), "tool_name": tool_call.name}
    return {"role": "tool", "tool_call_id": tool_call.id, "content": str(result)}
