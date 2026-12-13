from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable
from html import unescape
from typing import Any

from openai import APIError, APIStatusError, AuthenticationError, OpenAI

from app.agents import AgentProfile
from app.config import AgentConfig
from app.provider_transform import ProviderTransform


MODEL_PRICING_PER_MILLION_TOKENS: dict[str, tuple[float, float]] = {
    "gpt-4.1": (2.0, 8.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "gpt-4.1-nano": (0.1, 0.4),
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.6),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


def is_retryable_llm_error(exc: Exception) -> bool:
    """Classify transient errors (429/5xx/network timeout) vs non-retryable client/context errors."""
    if isinstance(exc, AuthenticationError):
        return False
    lowered = str(exc).lower()
    if any(token in lowered for token in ("maximum context length", "context length", "prompt is too long", "invalid api key")):
        return False
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in {408, 429, 500, 502, 503, 504}
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    err_name = type(exc).__name__.lower()
    if any(key in err_name for key in ("ratelimit", "timeout", "connection", "internalserver", "serviceunavailable")):
        return True
    return any(key in lowered for key in ("rate limit", "429", "502", "503", "504", "timed out", "temporarily unavailable"))


class LLMClient:
    def __init__(
        self,
        config: AgentConfig,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        kwargs: dict[str, Any] = {"api_key": config.openai_api_key, "timeout": 60.0}
        if config.effective_openai_base_url:
            kwargs["base_url"] = config.effective_openai_base_url
        self.client = OpenAI(**kwargs)
        self.default_model_name = config.model_name
        self.default_base_url = config.effective_openai_base_url
        self.api_key = config.openai_api_key
        self.fallback_models = list(config.fallback_models)
        self.max_retries = max(0, int(config.max_retries))
        self.retry_base_delay_seconds = max(0.0, float(config.retry_base_delay_seconds))
        self._sleep = sleep_fn

    def complete(
        self,
        system_parts: list[str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, object]],
        agent_profile: AgentProfile,
        stream: bool = False,
        on_text_delta: Callable[[str], None] | None = None,
        tool_choice: str = "auto",
    ) -> dict[str, Any]:
        primary_model = agent_profile.model_name or self.default_model_name
        candidate_models = [primary_model]
        for model in self.fallback_models:
            if model and model not in candidate_models:
                candidate_models.append(model)

        total_retries = 0
        last_exc: Exception | None = None
        for model_idx, model_name in enumerate(candidate_models):
            effective_profile = (
                agent_profile
                if model_name == primary_model
                else agent_profile.model_copy(update={"model_name": model_name})
            )
            for attempt in range(self.max_retries + 1):
                try:
                    if stream:
                        reply = self._complete_streaming(
                            system_parts, messages, tools, effective_profile, on_text_delta, tool_choice
                        )
                    else:
                        reply = self._complete_once(
                            system_parts, messages, tools, effective_profile, tool_choice
                        )
                    usage = reply.get("usage")
                    if isinstance(usage, dict):
                        if total_retries > 0:
                            usage["retry_attempts"] = total_retries
                        if model_idx > 0:
                            usage["fallback_from"] = primary_model
                    return reply
                except Exception as exc:
                    last_exc = exc
                    if not is_retryable_llm_error(exc):
                        raise
                    if attempt < self.max_retries:
                        total_retries += 1
                        delay = self.retry_base_delay_seconds * (2**attempt)
                        if delay > 0:
                            delay += random.uniform(0.0, 0.25 * self.retry_base_delay_seconds)
                            self._sleep(delay)
                        continue
                    break

        assert last_exc is not None
        raise last_exc

    def _complete_once(
        self,
        system_parts: list[str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, object]],
        agent_profile: AgentProfile,
        tool_choice: str,
    ) -> dict[str, Any]:
        client = self._get_client(agent_profile)
        transform = self._build_transform(agent_profile)
        started = time.perf_counter()
        response = client.chat.completions.create(
            model=agent_profile.model_name or self.default_model_name,
            tools=transform.transform_tools(tools),
            tool_choice=tool_choice,
            messages=transform.transform_messages(system_parts, messages),
            **transform.transform_request_options(agent_profile),
        )
        usage = self._build_usage_payload(
            raw_usage=getattr(response, "usage", None),
            latency_ms=int((time.perf_counter() - started) * 1000),
            model_name=agent_profile.model_name or self.default_model_name,
            provider_family=transform.family,
        )
        message = response.choices[0].message
        tool_calls = message.tool_calls or []
        if tool_calls:
            parsed_calls = [
                {
                    "tool_call_id": call.id,
                    "tool_name": call.function.name,
                    "tool_arguments": self._safe_json_loads(call.function.arguments or "{}"),
                }
                for call in tool_calls
            ]
            first = parsed_calls[0]
            return {
                "mode": "tool",
                "tool_calls": parsed_calls,
                "tool_call_id": first["tool_call_id"],
                "tool_name": first["tool_name"],
                "tool_arguments": first["tool_arguments"],
                "message": message.content or "",
                "usage": usage,
            }
        dsml_call = self._extract_textual_tool_call(message.content or "", transform, tool_choice)
        if dsml_call is not None:
            dsml_call["usage"] = usage
            return dsml_call
        return {"mode": "final", "message": message.content or "", "usage": usage}

    def _complete_streaming(
        self,
        system_parts: list[str],
        messages: list[dict[str, Any]],
        tools: list[dict[str, object]],
        agent_profile: AgentProfile,
        on_text_delta: Callable[[str], None] | None,
        tool_choice: str,
    ) -> dict[str, Any]:
        client = self._get_client(agent_profile)
        transform = self._build_transform(agent_profile)
        started = time.perf_counter()
        stream = client.chat.completions.create(
            model=agent_profile.model_name or self.default_model_name,
            tools=transform.transform_tools(tools),
            tool_choice=tool_choice,
            stream=True,
            messages=transform.transform_messages(system_parts, messages),
            **transform.transform_request_options(agent_profile),
        )
        content_parts: list[str] = []
        tool_calls: dict[int, dict[str, str]] = {}
        raw_usage = None
        for chunk in stream:
            if not chunk.choices:
                if getattr(chunk, "usage", None) is not None:
                    raw_usage = chunk.usage
                continue
            delta = chunk.choices[0].delta
            text_delta = delta.content or ""
            if text_delta:
                content_parts.append(text_delta)
                if on_text_delta is not None:
                    on_text_delta(text_delta)
            if delta.tool_calls:
                for partial_call in delta.tool_calls:
                    index = partial_call.index
                    bucket = tool_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if partial_call.id:
                        bucket["id"] = partial_call.id
                    if partial_call.function:
                        if partial_call.function.name:
                            bucket["name"] = partial_call.function.name
                        if partial_call.function.arguments:
                            bucket["arguments"] += partial_call.function.arguments
            if getattr(chunk, "usage", None) is not None:
                raw_usage = chunk.usage
        usage = self._build_usage_payload(
            raw_usage=raw_usage,
            latency_ms=int((time.perf_counter() - started) * 1000),
            model_name=agent_profile.model_name or self.default_model_name,
            provider_family=transform.family,
        )
        if tool_calls:
            parsed_calls = [
                {
                    "tool_call_id": tool_calls[idx]["id"],
                    "tool_name": tool_calls[idx]["name"],
                    "tool_arguments": self._safe_json_loads(tool_calls[idx]["arguments"] or "{}"),
                }
                for idx in sorted(tool_calls)
            ]
            first = parsed_calls[0]
            return {
                "mode": "tool",
                "tool_calls": parsed_calls,
                "tool_call_id": first["tool_call_id"],
                "tool_name": first["tool_name"],
                "tool_arguments": first["tool_arguments"],
                "message": "".join(content_parts),
                "usage": usage,
            }
        content = "".join(content_parts)
        dsml_call = self._extract_textual_tool_call(content, transform, tool_choice)
        if dsml_call is not None:
            dsml_call["usage"] = usage
            return dsml_call
        return {"mode": "final", "message": content, "usage": usage}

    def _get_client(self, agent_profile: AgentProfile) -> OpenAI:
        if not agent_profile.openai_base_url or agent_profile.openai_base_url == self.default_base_url:
            return self.client
        return OpenAI(api_key=self.api_key, base_url=agent_profile.openai_base_url)

    def _build_transform(self, agent_profile: AgentProfile) -> ProviderTransform:
        model_name = agent_profile.model_name or self.default_model_name
        base_url = agent_profile.openai_base_url or self.default_base_url
        return ProviderTransform(model_name=model_name, base_url=base_url)

    def _build_usage_payload(
        self,
        raw_usage: Any,
        latency_ms: int,
        model_name: str,
        provider_family: str,
    ) -> dict[str, Any]:
        usage_data: dict[str, Any] = {}
        if raw_usage is not None:
            if hasattr(raw_usage, "model_dump"):
                usage_data = raw_usage.model_dump()
            elif isinstance(raw_usage, dict):
                usage_data = dict(raw_usage)
            else:
                usage_data = {
                    key: getattr(raw_usage, key)
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens")
                    if getattr(raw_usage, key, None) is not None
                }

        usage_data = self._flatten_usage_payload(usage_data)
        input_tokens = int(usage_data.get("prompt_tokens", usage_data.get("input_tokens", 0)) or 0)
        output_tokens = int(usage_data.get("completion_tokens", usage_data.get("output_tokens", 0)) or 0)
        total_tokens = int(usage_data.get("total_tokens", input_tokens + output_tokens) or 0)
        estimated_cost = self._estimate_cost(model_name, input_tokens, output_tokens)
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "latency_ms": latency_ms,
            "estimated_cost_usd": round(estimated_cost, 8),
            "model_name": model_name,
            "provider_family": provider_family,
        }

    def _flatten_usage_payload(self, usage_data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(usage_data, dict):
            return {}
        flattened = dict(usage_data)
        for key in ("input_tokens_details", "output_tokens_details", "prompt_tokens_details", "completion_tokens_details"):
            details = flattened.get(key)
            if hasattr(details, "model_dump"):
                flattened[key] = details.model_dump()
        return flattened

    def _safe_json_loads(self, raw: str) -> dict[str, Any]:
        raw = raw.strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            repaired = raw
            if repaired.count("{") > repaired.count("}"):
                repaired += "}" * (repaired.count("{") - repaired.count("}"))
            if repaired.count("[") > repaired.count("]"):
                repaired += "]" * (repaired.count("[") - repaired.count("]"))
            try:
                parsed = json.loads(repaired)
            except json.JSONDecodeError:
                return {"_raw": raw}
        return parsed if isinstance(parsed, dict) else {"value": parsed}

    def _estimate_cost(self, model_name: str, input_tokens: int, output_tokens: int) -> float:
        pricing = MODEL_PRICING_PER_MILLION_TOKENS.get(model_name.lower())
        if pricing is None:
            return 0.0
        input_rate, output_rate = pricing
        return (input_tokens / 1_000_000 * input_rate) + (output_tokens / 1_000_000 * output_rate)

    def _extract_textual_tool_call(
        self,
        content: str,
        transform: ProviderTransform,
        tool_choice: str,
    ) -> dict[str, Any] | None:
        if tool_choice == "none":
            return None
        if transform.family != "deepseek":
            return None

        invoke_pattern = re.compile(
            r"<[^<>\n/]*invoke\s+name=[\"']([^\"']+)[\"'][^>]*>(.*?)</[^<>\n/]*invoke>",
            re.DOTALL | re.IGNORECASE,
        )
        tool_match = invoke_pattern.search(content)
        if tool_match is None:
            return None

        tool_name = unescape(tool_match.group(1)).strip()
        invoke_body = tool_match.group(2)
        parameters: dict[str, Any] = {}
        parameter_pattern = re.compile(
            r"<[^<>\n/]*parameter\s+name=[\"']([^\"']+)[\"'][^>]*>(.*?)</[^<>\n/]*parameter>",
            re.DOTALL | re.IGNORECASE,
        )
        for param_match in parameter_pattern.finditer(invoke_body):
            key = unescape(param_match.group(1)).strip()
            value = unescape(param_match.group(2)).strip()
            parameters[key] = value

        cleaned = re.sub(
            r"<[^<>\n/]*(?:tool_calls|function_calls)[^>]*>.*?</[^<>\n/]*(?:tool_calls|function_calls)>",
            "",
            content,
            flags=re.DOTALL | re.IGNORECASE,
        ).strip()
        if cleaned == content.strip():
            cleaned = invoke_pattern.sub("", content).strip()
        return {
            "mode": "tool",
            "tool_call_id": f"dsml_{tool_name}",
            "tool_name": tool_name,
            "tool_arguments": parameters,
            "message": cleaned,
        }

def format_llm_error(exc: Exception, config: AgentConfig) -> str:
    if isinstance(exc, AuthenticationError):
        target = config.effective_openai_base_url or "the configured provider"
        return f"Authentication failed for {target}. Check OPENAI_API_KEY and provider/base URL configuration."
    if isinstance(exc, APIStatusError):
        return f"Provider returned HTTP {exc.status_code}: {exc.response}"
    if isinstance(exc, APIError):
        return f"Provider request failed: {exc}"
    return f"{type(exc).__name__}: {exc}"

