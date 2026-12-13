from __future__ import annotations

from app.agents import get_agent_profile
from app.config import AgentConfig


def build_agent_prompt(config: AgentConfig, agent_name: str) -> str | None:
    return get_agent_profile(config, agent_name).prompt
