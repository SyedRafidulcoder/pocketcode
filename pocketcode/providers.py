"""Zero-dependency HTTP + SSE streaming clients for Anthropic and OpenAI-compatible APIs."""

from __future__ import annotations

import json
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import __version__
from .config import Config

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_TIMEOUT = 60


def resolve_reasoning_effort(config: Config, override: Optional[str] = None) -> Optional[str]:
    """Map configured reasoning effort to a provider-compatible chat-completions value."""
    raw = (config.reasoning_effort if override is None else override).strip().lower()
    if raw in ("", "default"):
        return None
    provider = config.provider.lower()
    model = config.model.lower()
    if provider == "openrouter":
        return raw
    if provider == "openai":
        if raw == "none" and any(k in model for k in ("gpt-6.2", "gpt-6.3", "gpt-6-astra", "gpt-6.1-sol")):
            return "low"
        return raw
    if provider == "gemini":
        if raw in ("none", "minimal") and ("gemini-3" in model or "gemini-4" in model or "gemini-helium" in model):
            return "low"
        return raw
    if provider == "groq":
        if "qwen" in model:
            return "none" if raw in ("none", "minimal", "low") else None
        if "gpt-oss" in model:
            return "low" if raw in ("none", "minimal") else raw
        return None
    return None


class ProviderError(RuntimeError):
    """Raised when an API request fails or returns malformed data."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ModelResponse:
    text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    stop_reason: str = ""
    usage: Usage = field(default_factory=Usage)
    reasoning: str = ""
    # Anthropic thinking blocks, which must be sent back unchanged during a tool loop.
    thinking_blocks: List[Dict[str, Any]] = field(default_factory=list)


def _anthropic_thinking(model: str) -> bool:
    """True for models that accept adaptive thinking (Claude 4.6 and newer)."""
    m = re.search(r"(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2})(?!\d))?", model.lower())
    return bool(m) and (int(m.group(1)), int(m.group(2) or 0)) >= (4, 6)


def _extract_error_message(body: str, status: int) -> str:
    msg = body.strip()
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("type") or err)
            elif isinstance(err, str):
                msg = err
            elif data.get("message"):
                msg = str(data["message"])
    except json.JSONDecodeError:
        pass
    if len(msg) > 400:
        msg = msg[:397] + "..."
    return f"HTTP {status}: {msg or 'request failed'}"


def _iter_sse_events(resp) -> Iterator[Tuple[Optional[str], str]]:
    """Parse Server-Sent Events lines from a file-like HTTP response."""
    event_name: Optional[str] = None
    data_lines: List[str] = []

    while True:
        raw = resp.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                yield event_name, "\n".join(data_lines)
                event_name = None
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())

    if data_lines:
        yield event_name, "\n".join(data_lines)


def _safe_json_loads(raw: str) -> Dict[str, Any]:
    raw = raw.strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"_raw": raw}


def _to_anthropic_messages(messages: List[Dict[str, Any]], model: str = "") -> List[Dict[str, Any]]:
    # Thinking is replayed only within the current tool loop, and only to the model that wrote it.
    loop_start = max((n for n, m in enumerate(messages) if m.get("role") == "user"), default=0)
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role")
        if role == "user":
            content = str(msg.get("content", ""))
            out.append({"role": "user", "content": content})
            i += 1
        elif role == "assistant":
            blocks: List[Dict[str, Any]] = []
            text = msg.get("content") or ""
            if i > loop_start and model and msg.get("model") == model:
                blocks.extend(msg.get("thinking_blocks") or [])
            if text:
                blocks.append({"type": "text", "text": text})
            for tc in msg.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["name"],
                        "input": tc.get("arguments") or {},
                    }
                )
            if not blocks:
                blocks.append({"type": "text", "text": ""})
            out.append({"role": "assistant", "content": blocks})
            i += 1
        elif role == "tool":
            # Group consecutive tool results into a single user message per Anthropic API spec.
            blocks = []
            while i < len(messages) and messages[i].get("role") == "tool":
                tmsg = messages[i]
                block: Dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": tmsg["tool_call_id"],
                    "content": str(tmsg.get("content", "")),
                }
                if tmsg.get("is_error"):
                    block["is_error"] = True
                blocks.append(block)
                i += 1
            out.append({"role": "user", "content": blocks})
        else:
            i += 1
    return out


def _to_openai_messages(system_prompt: str, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if system_prompt:
        out.append({"role": "system", "content": system_prompt})
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            out.append({"role": "user", "content": str(msg.get("content", ""))})
        elif role == "assistant":
            entry: Dict[str, Any] = {
                "role": "assistant",
                "content": msg.get("content") or None,
            }
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": json.dumps(tc.get("arguments") or {}),
                        },
                    }
                    for tc in tool_calls
                ]
            if entry["content"] is None and not tool_calls:
                entry["content"] = ""
            out.append(entry)
        elif role == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": msg["tool_call_id"],
                    "content": str(msg.get("content", "")),
                }
            )
    return out


def _to_anthropic_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "input_schema": t["parameters"],
        }
        for t in tools
    ]


def _to_openai_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in tools
    ]


def _call_anthropic(
    config: Config,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    on_text_delta: Optional[Callable[[str], None]] = None,
    stream: bool = True,
    reasoning_effort: Optional[str] = None,
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    api_key = config.resolve_api_key()
    if not api_key:
        raise ProviderError(
            f"Missing API key for {config.provider}. Run `pc setup` or set {config.preset().env_var}."
        )

    base_url = config.resolve_base_url()
    url = base_url if base_url.endswith("/v1/messages") else f"{base_url}/v1/messages"

    payload: Dict[str, Any] = {
        "model": config.model,
        "max_tokens": config.max_tokens,
        "messages": _to_anthropic_messages(messages, config.model),
        "stream": stream,
    }
    if system_prompt:
        payload["system"] = system_prompt
    if tools:
        payload["tools"] = _to_anthropic_tools(tools)
    effort = (config.reasoning_effort if reasoning_effort is None else reasoning_effort).lower()
    if effort in ("low", "medium", "high") and _anthropic_thinking(config.model):
        payload["thinking"] = {"type": "adaptive", "display": "summarized"}
        payload["output_config"] = {"effort": effort}
        payload["max_tokens"] = max(config.max_tokens, 16000)  # thinking counts toward the limit
    elif config.temperature is not None:
        payload["temperature"] = config.temperature

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "User-Agent": f"pocketcode/{__version__}",
    }
    for k, v in config.preset().extra_headers:
        headers[k] = v

    timeout = config.request_timeout if getattr(config, "request_timeout", 0) > 0 else DEFAULT_TIMEOUT

    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if not stream:
                    data = json.loads(resp.read().decode("utf-8"))
                    return _parse_anthropic_json(data, on_text_delta, on_thinking_delta)
                return _parse_anthropic_stream(resp, on_text_delta, on_thinking_delta)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            # A proxy or older model may reject thinking: retry once without it.
            if attempt == 0 and e.code == 400 and any(k in body.lower() for k in ("thinking", "output_config", "effort")):
                payload.pop("thinking", None)
                payload.pop("output_config", None)
                payload["max_tokens"] = config.max_tokens
                payload["messages"] = _to_anthropic_messages(messages)
                continue
            raise ProviderError(_extract_error_message(body, e.code), status=e.code) from e
        except (TimeoutError, socket.timeout) as e:
            raise ProviderError(
                f"Request timed out after {timeout}s. Try a faster model or check network."
            ) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise ProviderError(
                    f"Request timed out after {timeout}s. Try a faster model or check network."
                ) from e
            raise ProviderError(f"Network error: {e.reason}") from e
    raise ProviderError("Request failed after compatibility retries.")


def _parse_anthropic_json(
    data: Dict[str, Any],
    on_text_delta: Optional[Callable[[str], None]],
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    texts: List[str] = []
    thinking: List[Dict[str, Any]] = []
    tool_calls: List[ToolCall] = []
    for block in data.get("content") or []:
        btype = block.get("type")
        if btype in ("thinking", "redacted_thinking"):
            thinking.append(block)
            if block.get("thinking") and on_thinking_delta:
                on_thinking_delta(str(block["thinking"]), True)
        elif btype == "text":
            t = str(block.get("text", ""))
            texts.append(t)
            if t and on_text_delta:
                on_text_delta(t)
        elif btype == "tool_use":
            tool_calls.append(
                ToolCall(
                    id=str(block.get("id", "")),
                    name=str(block.get("name", "")),
                    arguments=block.get("input") if isinstance(block.get("input"), dict) else {},
                )
            )
    usage_raw = data.get("usage") or {}
    return ModelResponse(
        thinking_blocks=thinking,
        reasoning="\n\n".join(str(b.get("thinking")) for b in thinking if b.get("thinking")),
        text="".join(texts),
        tool_calls=tool_calls,
        stop_reason=str(data.get("stop_reason") or ""),
        usage=Usage(
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
        ),
    )


def _parse_anthropic_stream(
    resp,
    on_text_delta: Optional[Callable[[str], None]],
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    text_parts: List[str] = []
    blocks: Dict[int, Dict[str, Any]] = {}
    stop_reason = ""
    usage = Usage()

    for event_name, data_str in _iter_sse_events(resp):
        if data_str == "[DONE]":
            break
        try:
            event = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        etype = event.get("type") or event_name

        if etype == "error":
            err = event.get("error") or {}
            raise ProviderError(str(err.get("message") or err))
        elif etype == "message_start":
            u = (event.get("message") or {}).get("usage") or {}
            usage.input_tokens = int(u.get("input_tokens") or usage.input_tokens)
            usage.output_tokens = int(u.get("output_tokens") or usage.output_tokens)
        elif etype == "content_block_start":
            idx = int(event.get("index", len(blocks)))
            cb = event.get("content_block") or {}
            if cb.get("type") == "tool_use":
                blocks[idx] = {
                    "type": "tool_use",
                    "id": str(cb.get("id", "")),
                    "name": str(cb.get("name", "")),
                    "input_json": "",
                    "initial_input": cb.get("input") if isinstance(cb.get("input"), dict) else {},
                }
            elif cb.get("type") == "thinking":
                blocks[idx] = {"type": "thinking", "thinking": "", "signature": "", "fresh": True}
            elif cb.get("type") == "redacted_thinking":
                blocks[idx] = {"type": "redacted_thinking", "data": cb.get("data", "")}
            else:
                blocks[idx] = {"type": "text"}
        elif etype == "content_block_delta":
            idx = int(event.get("index", 0))
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                chunk = str(delta.get("text", ""))
                if chunk:
                    text_parts.append(chunk)
                    if on_text_delta:
                        on_text_delta(chunk)
            elif dtype in ("thinking_delta", "signature_delta"):
                b = blocks.get(idx)
                if b and b["type"] == "thinking":
                    if dtype == "signature_delta":
                        b["signature"] += str(delta.get("signature", ""))
                    elif delta.get("thinking"):
                        b["thinking"] += str(delta["thinking"])
                        if on_thinking_delta:
                            on_thinking_delta(str(delta["thinking"]), b["fresh"])
                        b["fresh"] = False
            elif dtype == "input_json_delta":
                if idx in blocks:
                    blocks[idx]["input_json"] += str(delta.get("partial_json", ""))
        elif etype == "message_delta":
            delta = event.get("delta") or {}
            if delta.get("stop_reason"):
                stop_reason = str(delta["stop_reason"])
            u = event.get("usage") or {}
            if u.get("input_tokens") is not None:
                usage.input_tokens = int(u["input_tokens"])
            if u.get("output_tokens") is not None:
                usage.output_tokens = int(u["output_tokens"])

    tool_calls: List[ToolCall] = []
    for idx in sorted(blocks):
        b = blocks[idx]
        if b.get("type") == "tool_use":
            raw_json = b.get("input_json", "")
            args = _safe_json_loads(raw_json) if raw_json.strip() else b.get("initial_input", {})
            tool_calls.append(ToolCall(id=b["id"], name=b["name"], arguments=args))

    thinking = [
        {k: v for k, v in blocks[i].items() if k != "fresh"}
        for i in sorted(blocks)
        if blocks[i]["type"] in ("thinking", "redacted_thinking")
    ]
    return ModelResponse(
        thinking_blocks=thinking,
        reasoning="\n\n".join(b["thinking"] for b in thinking if b.get("thinking")),
        text="".join(text_parts),
        tool_calls=tool_calls,
        stop_reason=stop_reason,
        usage=usage,
    )


def _call_openai(
    config: Config,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    on_text_delta: Optional[Callable[[str], None]] = None,
    stream: bool = True,
    reasoning_effort: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    preset = config.preset()
    api_key = config.resolve_api_key()
    if preset.requires_key and not api_key:
        raise ProviderError(
            f"Missing API key for {config.provider}. Run `pc setup` or set {preset.env_var}."
        )

    base_url = config.resolve_base_url()
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

    payload: Dict[str, Any] = {
        "model": config.model,
        "messages": _to_openai_messages(system_prompt, messages),
        "max_tokens": config.max_tokens,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = _to_openai_tools(tools)
        payload["tool_choice"] = "auto"
    effort = resolve_reasoning_effort(config, reasoning_effort)
    if effort is not None:
        payload["reasoning_effort"] = effort
    if config.temperature is not None:
        payload["temperature"] = config.temperature

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": f"pocketcode/{__version__}",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for k, v in preset.extra_headers:
        headers[k] = v

    timeout = config.request_timeout if getattr(config, "request_timeout", 0) > 0 else DEFAULT_TIMEOUT

    def _send(body_dict: Dict[str, Any]) -> ModelResponse:
        req = urllib.request.Request(
            url,
            data=json.dumps(body_dict).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not stream:
                data = json.loads(resp.read().decode("utf-8"))
                return _parse_openai_json(data, on_text_delta)
            return _parse_openai_stream(
                resp, on_text_delta, on_status=on_status, on_thinking_delta=on_thinking_delta
            )

    for _attempt in range(3):
        try:
            return _send(payload)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code == 400:
                if stream and "stream_options" in body and "stream_options" in payload:
                    payload.pop("stream_options", None)
                    continue
                if "reasoning" in body.lower() and "reasoning_effort" in payload:
                    payload.pop("reasoning_effort", None)
                    continue
            raise ProviderError(_extract_error_message(body, e.code), status=e.code) from e
        except (TimeoutError, socket.timeout) as e:
            raise ProviderError(
                f"Request timed out after {timeout}s. Try a faster model, /effort none, or check network."
            ) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise ProviderError(
                    f"Request timed out after {timeout}s. Try a faster model, /effort none, or check network."
                ) from e
            raise ProviderError(f"Network error: {e.reason}") from e

    raise ProviderError("Request failed after compatibility retries.")


def _parse_openai_json(
    data: Dict[str, Any], on_text_delta: Optional[Callable[[str], None]]
) -> ModelResponse:
    if data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise ProviderError(str(msg))
    choices = data.get("choices") or []
    choice = choices[0] if choices else {}
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    if isinstance(text, list):
        text = "".join(str(p.get("text", "")) for p in text if isinstance(p, dict))
    text = str(text)
    if text and on_text_delta:
        on_text_delta(text)

    tool_calls: List[ToolCall] = []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        tool_calls.append(
            ToolCall(
                id=str(tc.get("id") or f"call_{i}"),
                name=str(fn.get("name") or ""),
                arguments=_safe_json_loads(str(fn.get("arguments") or "{}")),
            )
        )
    usage_raw = data.get("usage") or {}
    return ModelResponse(
        text=text,
        tool_calls=tool_calls,
        stop_reason=str(choice.get("finish_reason") or ""),
        usage=Usage(
            input_tokens=int(usage_raw.get("prompt_tokens") or 0),
            output_tokens=int(usage_raw.get("completion_tokens") or 0),
        ),
    )


def _parse_openai_stream(
    resp,
    on_text_delta: Optional[Callable[[str], None]],
    on_status: Optional[Callable[[str], None]] = None,
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    text_parts: List[str] = []
    tc_acc: Dict[int, Dict[str, str]] = {}
    stop_reason = ""
    usage = Usage()
    announced_thinking = False
    think_parts = []

    for _event_name, data_str in _iter_sse_events(resp):
        if data_str == "[DONE]":
            break
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        if chunk.get("error"):
            err = chunk["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ProviderError(str(msg))

        u = chunk.get("usage")
        if isinstance(u, dict):
            if u.get("prompt_tokens") is not None:
                usage.input_tokens = int(u["prompt_tokens"])
            if u.get("completion_tokens") is not None:
                usage.output_tokens = int(u["completion_tokens"])

        choices = chunk.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        if choice.get("finish_reason"):
            stop_reason = str(choice["finish_reason"])
        delta = choice.get("delta") or {}

        if (
            not announced_thinking
            and not text_parts
            and (delta.get("reasoning") or delta.get("reasoning_content"))
        ):
            announced_thinking = True
            if on_status:
                on_status("thinking...")

        thought = delta.get("reasoning") or delta.get("reasoning_content")
        if isinstance(thought, str) and thought:
            if on_thinking_delta:
                on_thinking_delta(thought, not think_parts)
            think_parts.append(thought)

        content = delta.get("content")
        if content:
            s = str(content)
            text_parts.append(s)
            if on_text_delta:
                on_text_delta(s)

        for tc in delta.get("tool_calls") or []:
            idx = int(tc.get("index", 0))
            slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["arguments"] += str(fn["arguments"])

    tool_calls: List[ToolCall] = []
    for idx in sorted(tc_acc):
        slot = tc_acc[idx]
        tool_calls.append(
            ToolCall(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                arguments=_safe_json_loads(slot["arguments"]),
            )
        )

    return ModelResponse(
        reasoning="".join(think_parts),
        text="".join(text_parts),
        tool_calls=tool_calls,
        stop_reason=stop_reason,
        usage=usage,
    )


def complete(
    config: Config,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    on_text_delta: Optional[Callable[[str], None]] = None,
    stream: Optional[bool] = None,
    reasoning_effort: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_thinking_delta: Optional[Callable[[str, bool], None]] = None,
) -> ModelResponse:
    """Send a completion request using the active provider's protocol."""
    use_stream = config.stream if stream is None else stream
    protocol = config.preset().protocol
    if protocol == "anthropic":
        return _call_anthropic(
            config, system_prompt, messages, tools, on_text_delta, use_stream,
            reasoning_effort=reasoning_effort, on_thinking_delta=on_thinking_delta,
        )
    return _call_openai(
        config,
        system_prompt,
        messages,
        tools,
        on_text_delta,
        use_stream,
        reasoning_effort=reasoning_effort,
        on_status=on_status,
        on_thinking_delta=on_thinking_delta,
    )
