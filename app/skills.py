from __future__ import annotations

from pathlib import Path
from urllib.request import Request, urlopen

from pydantic import BaseModel

from app.agents import AgentProfile
from app.config import AgentConfig
from app.config_markdown import ParsedMarkdown, parse, parse_text
from app.domain.permission import PermissionEvaluator


EXTERNAL_DIR_NAMES = (".claude", ".agents")


class SkillInfo(BaseModel):
    name: str
    description: str
    location: str
    content: str


class SkillRegistry:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self._skills: dict[str, SkillInfo] | None = None
        self._dirs: set[str] = set()

    def get(self, name: str) -> SkillInfo | None:
        return self._load().get(name)

    def all(self) -> list[SkillInfo]:
        return sorted(self._load().values(), key=lambda item: item.name.lower())

    def dirs(self) -> list[str]:
        self._load()
        return sorted(self._dirs)

    def available(self, agent_profile: AgentProfile | None = None) -> list[SkillInfo]:
        skills = self.all()
        if agent_profile is None:
            return skills
        evaluator = PermissionEvaluator(agent_profile.permission_rules)
        return [
            skill
            for skill in skills
            if evaluator.evaluate("skill", subject=skill.name, default="allow").action != "deny"
        ]

    def fmt(self, skills: list[SkillInfo], verbose: bool = False) -> str:
        if not skills:
            return "No skills are currently available."
        if verbose:
            lines = ["<available_skills>"]
            for skill in skills:
                lines.extend(
                    [
                        "  <skill>",
                        f"    <name>{skill.name}</name>",
                        f"    <description>{skill.description}</description>",
                        f"    <location>{Path(skill.location).resolve()}</location>",
                        "  </skill>",
                    ]
                )
            lines.append("</available_skills>")
            return "\n".join(lines)
        return "\n".join(["## Available Skills", *[f"- **{skill.name}**: {skill.description}" for skill in skills]])

    def _load(self) -> dict[str, SkillInfo]:
        if self._skills is not None:
            return self._skills
        skills: dict[str, SkillInfo] = {}
        self._dirs = set()
        for path in self._candidate_skill_files():
            skill = self._read_skill(path)
            if skill is None:
                continue
            self._dirs.add(str(Path(skill.location).parent))
            skills[skill.name] = skill
        for url in self.config.parsed_skill_urls:
            skill = self._fetch_remote_skill(url)
            if skill is None:
                continue
            skills[skill.name] = skill
        self._skills = skills
        return skills

    def _candidate_skill_files(self) -> list[Path]:
        candidates: list[Path] = []
        seen: set[str] = set()

        for external in EXTERNAL_DIR_NAMES:
            root = Path.home() / external / "skills"
            candidates.extend(self._scan_skill_dir(root, seen))

        for current in [self.config.resolved_workspace, *self.config.resolved_workspace.parents]:
            for external in EXTERNAL_DIR_NAMES:
                root = current / external / "skills"
                candidates.extend(self._scan_skill_dir(root, seen))

        for name in ("skill", "skills"):
            root = self.config.resolved_workspace / name
            candidates.extend(self._scan_skill_dir(root, seen))

        for root in self.config.parsed_skill_paths:
            candidates.extend(self._scan_skill_dir(root, seen))
        return candidates

    def _scan_skill_dir(self, root: Path, seen: set[str]) -> list[Path]:
        if not root.exists() or not root.is_dir():
            return []
        matches: list[Path] = []
        for path in root.rglob("SKILL.md"):
            normalized = str(path.resolve())
            if normalized in seen:
                continue
            seen.add(normalized)
            matches.append(path.resolve())
        return matches

    def _read_skill(self, path: Path) -> SkillInfo | None:
        try:
            parsed = parse(path)
        except Exception:
            return None
        return self._skill_from_parsed(parsed, str(path.resolve()))

    def _fetch_remote_skill(self, url: str) -> SkillInfo | None:
        try:
            request = Request(url, headers={"User-Agent": "python-coding-agent"})
            with urlopen(request, timeout=8) as response:
                content = response.read().decode("utf-8")
        except Exception:
            return None
        try:
            parsed = _parse_remote_markdown(content)
        except Exception:
            return None
        return self._skill_from_parsed(parsed, url)

    def _skill_from_parsed(self, parsed: ParsedMarkdown, location: str) -> SkillInfo | None:
        name = parsed.data.get("name", "").strip()
        description = parsed.data.get("description", "").strip()
        if not name or not description:
            return None
        return SkillInfo(name=name, description=description, location=location, content=parsed.content.strip())


def _parse_remote_markdown(content: str) -> ParsedMarkdown:
    return parse_text(content)
