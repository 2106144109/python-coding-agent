from __future__ import annotations

from pathlib import Path
from urllib.request import Request, urlopen

from app.config import AgentConfig


PROJECT_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "CONTEXT.md")


def build_instruction_prompts(config: AgentConfig) -> list[str]:
    prompts: list[str] = []
    seen_sources: set[str] = set()
    seen_contents: set[str] = set()
    project_file = _find_project_instruction(config.resolved_workspace)
    if project_file:
        _append_prompt(prompts, seen_sources, seen_contents, str(project_file), _safe_read(project_file))

    global_file = config.resolved_global_instruction_file
    if global_file:
        _append_prompt(prompts, seen_sources, seen_contents, str(global_file), _safe_read(global_file))

    for path in config.parsed_extra_instruction_files:
        _append_prompt(prompts, seen_sources, seen_contents, str(path), _safe_read(path))
    for url in config.parsed_extra_instruction_urls:
        _append_prompt(prompts, seen_sources, seen_contents, url, _safe_fetch(url))
    return prompts


def _find_project_instruction(workspace: Path) -> Path | None:
    for current in [workspace, *workspace.parents]:
        for name in PROJECT_INSTRUCTION_FILES:
            candidate = current / name
            if candidate.exists() and candidate.is_file():
                return candidate
    return None


def _safe_read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _safe_fetch(url: str) -> str:
    try:
        request = Request(url, headers={"User-Agent": "python-coding-agent"})
        with urlopen(request, timeout=5) as response:
            return response.read().decode("utf-8").strip()
    except Exception:
        return ""


def _append_prompt(
    prompts: list[str],
    seen_sources: set[str],
    seen_contents: set[str],
    source: str,
    content: str,
) -> None:
    normalized_source = source.strip()
    if not normalized_source or not content:
        return
    if normalized_source in seen_sources:
        return
    if content in seen_contents:
        return
    seen_sources.add(normalized_source)
    seen_contents.add(content)
    prompts.append(f"Instructions from: {normalized_source}\n{content}")
