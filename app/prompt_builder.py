from __future__ import annotations

from app.agents import get_agent_profile
from app.config import AgentConfig, PromptContext
from app.domain.memory import ProjectMemoryStore
from app.prompts.agents import build_agent_prompt
from app.prompts.environment import build_environment_prompt
from app.prompts.instructions import build_instruction_prompts
from app.prompts.provider import build_provider_prompt
from app.prompts.runtime import build_runtime_reminders


def build_system_prompt(config: AgentConfig, context: PromptContext) -> list[str]:
    profile = get_agent_profile(config, context.agent_name)
    primary_prompt = build_agent_prompt(config, context.agent_name) or build_provider_prompt(profile.model_name or config.model_name)
    memory_block = ProjectMemoryStore(config.resolved_session_dir).render_prompt_block()
    sections = [
        primary_prompt,
        build_environment_prompt(config, context),
        *build_instruction_prompts(config),
        memory_block,
        *build_runtime_reminders(context),
    ]
    if config.extra_system_prompt.strip():
        sections.append(config.extra_system_prompt.strip())
    return [section for section in sections if section.strip()]
