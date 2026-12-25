"""LLM provider adapters for OpenRouter, Google Gemini, and local OpenAI-compatible endpoints."""

import json
import time
from typing import Any, Dict, List, Optional, Callable
import requests


class ProviderError(RuntimeError):
    pass


def _request_with_retry(post_fn, max_retries: int = 3, initial_delay: float = 1.0):
    """Execute an HTTP request with exponential backoff on rate limits (429) and transient server errors (5xx)."""
    delay = initial_delay
    last_err = None
    for attempt in range(max_retries):
        try:
            r = post_fn()
            if r.status_code in {429, 500, 502, 503, 504} and attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2.0
                continue
            return r
        except requests.RequestException as e:
            last_err = e
            if attempt < max_retries - 1:
                time.sleep(delay)
                delay *= 2.0
            else:
                raise
    if last_err:
        raise last_err


class OpenRouterProvider:
    """OpenRouter and OpenAI-compatible chat-completions adapter."""

    def __init__(self, api_key: str, model: str, base_url: str = "https://openrouter.ai/api/v1"):
        if not api_key:
            raise ProviderError("OPENROUTER_API_KEY is not set. Set it in your .env file or environment.")
        self.key, self.model = api_key, model
        self.base_url = base_url.rstrip("/")

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        on_token: Optional[Callable[[str], None]] = None,
        stream: bool = False
    ) -> Dict[str, Any]:
        should_stream = bool(stream or on_token)
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "X-Title": "Dev-Mate"
        }
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto"
        }
        if should_stream:
            payload["stream"] = True

        try:
            r = _request_with_retry(
                lambda: requests.post(
                    url,
                    headers=headers,
                    json=payload,
                    stream=should_stream,
                    timeout=180,
                )
            )
        except requests.RequestException as e:
            raise ProviderError(f"Connection failed ({self.base_url}): {e}")

        if not r.ok:
            raise ProviderError(f"Provider HTTP {r.status_code}: {r.text[:2000]}")

        if not should_stream:
            try:
                data = r.json()
            except ValueError:
                raise ProviderError("Provider returned invalid JSON response")

            choices = data.get("choices") or []
            if not choices:
                error_msg = data.get("error", "No response choices returned by provider")
                raise ProviderError(f"Provider API error: {error_msg}")

            msg = choices[0].get("message") or {}
            return {
                "type": "tool" if msg.get("tool_calls") else "text",
                "message": msg
            }

        # Streaming mode: parse Server-Sent Events (SSE)
        full_content = ""
        tool_calls_map: Dict[int, Dict[str, Any]] = {}

        try:
            for raw_line in r.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}

                # Stream text content
                text_chunk = delta.get("content")
                if text_chunk:
                    full_content += text_chunk
                    if on_token:
                        try:
                            on_token(text_chunk)
                        except Exception:
                            pass

                # Accumulate tool calls across chunks
                tc_list = delta.get("tool_calls") or []
                for tc in tc_list:
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_map:
                        tool_calls_map[idx] = {
                            "id": tc.get("id") or f"call_{idx}",
                            "type": tc.get("type") or "function",
                            "function": {"name": "", "arguments": ""}
                        }
                    target = tool_calls_map[idx]
                    if tc.get("id"):
                        target["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        target["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        target["function"]["arguments"] += fn["arguments"]
        except requests.RequestException as e:
            raise ProviderError(f"Streaming connection interrupted ({self.base_url}): {e}")

        ordered_calls = [tool_calls_map[k] for k in sorted(tool_calls_map.keys())] if tool_calls_map else []
        msg_out: Dict[str, Any] = {
            "role": "assistant",
            "content": full_content or None
        }
        if ordered_calls:
            msg_out["tool_calls"] = ordered_calls

        return {
            "type": "tool" if ordered_calls else "text",
            "message": msg_out
        }


class GoogleProvider:
    """Gemini generateContent adapter using the public REST API with function-calling."""

    def __init__(self, api_key: str, model: str):
        if not api_key:
            raise ProviderError("GOOGLE_API_KEY is not set. Set it in your .env file or environment.")
        self.key, self.model = api_key, model

    @staticmethod
    def _convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        declarations = []
        for t in tools:
            f = t["function"]
            declarations.append({
                "name": f["name"],
                "description": f.get("description", ""),
                "parameters": f.get("parameters", {})
            })
        return [{"functionDeclarations": declarations}]

    @staticmethod
    def _convert_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        contents = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                continue

            if role == "user":
                contents.append({
                    "role": "user",
                    "parts": [{"text": str(m.get("content", ""))}]
                })

            elif role == "assistant":
                parts = []
                if m.get("content"):
                    parts.append({"text": str(m["content"])})

                for tc in m.get("tool_calls", []):
                    fn = tc.get("function", {})
                    raw_args = fn.get("arguments", "{}")
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    except json.JSONDecodeError:
                        args = {}

                    parts.append({
                        "functionCall": {
                            "name": fn.get("name", ""),
                            "args": args if isinstance(args, dict) else {},
                            "id": tc.get("id", "")
                        }
                    })

                contents.append({"role": "model", "parts": parts or [{"text": ""}]})

            elif role == "tool":
                # Gemini accepts function responses as functionResponse parts
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            "name": m.get("name", "tool"),
                            "response": {"result": str(m.get("content", ""))}
                        }
                    }]
                })

        return contents

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: List[Dict[str, Any]],
        on_token: Optional[Callable[[str], None]] = None,
        stream: bool = False
    ) -> Dict[str, Any]:
        system = next((m["content"] for m in messages if m.get("role") == "system"), "")
        body: Dict[str, Any] = {
            "contents": self._convert_messages(messages),
            "tools": self._convert_tools(tools)
        }

        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        should_stream = bool(stream or on_token)
        endpoint = "streamGenerateContent?alt=sse" if should_stream else "generateContent"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:{endpoint}"

        try:
            r = _request_with_retry(
                lambda: requests.post(
                    url,
                    headers={"x-goog-api-key": self.key, "Content-Type": "application/json"},
                    json=body,
                    stream=should_stream,
                    timeout=180,
                )
            )
        except requests.RequestException as e:
            raise ProviderError(f"Google Gemini connection failed: {e}")

        if not r.ok:
            raise ProviderError(f"Google HTTP {r.status_code}: {r.text[:2000]}")

        if not should_stream:
            try:
                data = r.json()
            except ValueError:
                raise ProviderError("Google Gemini returned invalid JSON response")

            candidates = data.get("candidates") or []
            if not candidates:
                feedback = data.get("promptFeedback") or {}
                block_reason = feedback.get("blockReason", "Blocked by safety filter or empty response")
                raise ProviderError(f"Google Gemini returned no candidates ({block_reason})")

            cand = candidates[0]
            finish_reason = cand.get("finishReason")
            if finish_reason in {"SAFETY", "RECITATION", "BLOCKLIST"}:
                raise ProviderError(f"Google Gemini response blocked by policy ({finish_reason})")

            content = cand.get("content") or {}
            parts = content.get("parts") or []
            text = "".join(p.get("text", "") for p in parts if "text" in p)

            calls = []
            for i, p in enumerate(parts):
                fc = p.get("functionCall")
                if fc:
                    args = fc.get("args") or {}
                    calls.append({
                        "id": fc.get("id", f"google-call-{i}"),
                        "type": "function",
                        "function": {
                            "name": fc.get("name", ""),
                            "arguments": json.dumps(args, ensure_ascii=False)
                        }
                    })

            msg: Dict[str, Any] = {"role": "assistant", "content": text}
            if calls:
                msg["tool_calls"] = calls

            return {"type": "tool" if calls else "text", "message": msg}

        # Streaming mode for Google Gemini
        full_content = ""
        calls = []

        try:
            for raw_line in r.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                candidates = chunk.get("candidates") or []
                if not candidates:
                    continue
                cand = candidates[0]
                finish_reason = cand.get("finishReason")
                if finish_reason in {"SAFETY", "RECITATION", "BLOCKLIST"}:
                    raise ProviderError(f"Google Gemini response blocked by policy ({finish_reason})")

                content_obj = cand.get("content") or {}
                parts = content_obj.get("parts") or []
                for p in parts:
                    if "text" in p:
                        piece = p["text"]
                        full_content += piece
                        if on_token:
                            try:
                                on_token(piece)
                            except Exception:
                                pass
                    if "functionCall" in p:
                        fc = p["functionCall"]
                        args = fc.get("args") or {}
                        calls.append({
                            "id": fc.get("id", f"google-call-{len(calls)}"),
                            "type": "function",
                            "function": {
                                "name": fc.get("name", ""),
                                "arguments": json.dumps(args, ensure_ascii=False)
                            }
                        })
        except requests.RequestException as e:
            raise ProviderError(f"Google Gemini streaming connection interrupted: {e}")

        msg_out: Dict[str, Any] = {"role": "assistant", "content": full_content}
        if calls:
            msg_out["tool_calls"] = calls

        return {"type": "tool" if calls else "text", "message": msg_out}


def make_provider(config):
    p = config.provider.lower()
    if p in {"google", "gemini"}:
        return GoogleProvider(config.google_key, config.google_model)
    elif p in {"ollama", "local"}:
        base_url = getattr(config, "ollama_base_url", "http://localhost:11434/v1")
        model = getattr(config, "ollama_model", "qwen2.5-coder:latest")
        return OpenRouterProvider(api_key="ollama", model=model, base_url=base_url)
    base_url = getattr(config, "openrouter_base_url", "https://openrouter.ai/api/v1")
    return OpenRouterProvider(config.openrouter_key, config.openrouter_model, base_url=base_url)


def get_provider(config, name: str = None):
    """Instantiate a specific provider by name, or fallback to configured provider."""
    chosen = (name or config.provider).lower()
    if chosen in {"google", "gemini"}:
        return GoogleProvider(config.google_key, config.google_model)
    elif chosen in {"ollama", "local"}:
        base_url = getattr(config, "ollama_base_url", "http://localhost:11434/v1")
        model = getattr(config, "ollama_model", "qwen2.5-coder:latest")
        return OpenRouterProvider(api_key="ollama", model=model, base_url=base_url)
    elif chosen in {"openrouter", "openai"}:
        base_url = getattr(config, "openrouter_base_url", "https://openrouter.ai/api/v1")
        return OpenRouterProvider(config.openrouter_key, config.openrouter_model, base_url=base_url)
    return make_provider(config)


