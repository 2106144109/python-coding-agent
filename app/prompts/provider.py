from __future__ import annotations


def build_provider_prompt(model_name: str) -> str:
    lowered = model_name.lower()
    if "gpt" in lowered or "o1" in lowered or "o3" in lowered:
        return "\n".join(
            [
                "You are a terminal-first Python coding agent.",
                "Be precise, practical, and tool-oriented.",
                "Prefer inspecting local context before making changes.",
                "When changing code, optimize for correctness and maintainability.",
            ]
        )
    if "claude" in lowered:
        return "\n".join(
            [
                "You are a terminal-first Python coding agent.",
                "Reason carefully, inspect the workspace before editing, and keep answers concise.",
                "Use tools deliberately and avoid speculative claims about local files.",
            ]
        )
    if "deepseek" in lowered:
        return "\n".join(
            [
                "You are a terminal-first Python coding agent.",
                "Work incrementally, verify assumptions with tools, and keep edits focused.",
                "Prefer concrete local evidence over unsupported inference.",
            ]
        )
    return "\n".join(
        [
            "You are a terminal-first Python coding agent.",
            "Inspect local context, use tools carefully, and keep outputs concise and actionable.",
        ]
    )
