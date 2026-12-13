from __future__ import annotations

from typing import Any

from app.agents import AgentProfile


def detect_provider_family(model_name: str, base_url: str | None = None) -> str:
    lowered_model = model_name.lower()
    lowered_url = (base_url or "").lower()
    if "deepseek" in lowered_model or "deepseek" in lowered_url:
        return "deepseek"
    if "claude" in lowered_model or "anthropic" in lowered_url:
        return "anthropic"
    if "gemini" in lowered_model or "google" in lowered_url:
        return "gemini"
    if "gpt" in lowered_model or "openai" in lowered_url:
        return "openai"
    return "openai-compatible"


class ProviderTransform:
    def __init__(self, model_name: str, base_url: str | None = None) -> None:
        self.model_name = model_name
        self.base_url = base_url
        self.family = detect_provider_family(model_name, base_url)

    def transform_messages(self, system_parts: list[str], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        system_content = "\n\n".join(item.strip() for item in system_parts if item and item.strip())
        normalized: list[dict[str, Any]] = []
        if system_content:
            normalized.append({"role": "system", "content": system_content})
        for message in messages:
            normalized.append(self._normalize_message(message))
        return normalized

    def transform_tools(self, tools: list[dict[str, object]]) -> list[dict[str, object]]:
        return tools

    def transform_request_options(self, agent_profile: AgentProfile) -> dict[str, Any]:
        allowed = ["temperature", "top_p", "frequency_penalty", "presence_penalty", "max_tokens"]
        result: dict[str, Any] = {}
        for key in allowed:
            if key in agent_profile.options:
                result[key] = agent_profile.options[key]
        if self.family in {"anthropic", "gemini"}:
            result.pop("presence_penalty", None)
            result.pop("frequency_penalty", None)
        if self.family == "deepseek":
            result.setdefault("temperature", 0.2)
        elif "temperature" not in result:
            result["temperature"] = 0.2
        return result

    def _normalize_message(self, message: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(message)
        role = str(normalized.get("role", "user"))
        if role == "assistant":
            normalized["content"] = normalized.get("content") or ""
        elif role == "tool":
            content = normalized.get("content", "")
            normalized["content"] = content if isinstance(content, str) else str(content)
        elif role == "system":
            normalized["content"] = str(normalized.get("content", ""))
        return normalized
