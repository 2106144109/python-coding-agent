from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel


class ProjectInfo(BaseModel):
    directory: str
    name: str
    vcs: str = "none"
    has_git: bool = False
    config_path: str | None = None
    bootstrap_commands: list[str] = []


def inspect_project(directory: str | Path, config_path: str | None = None) -> ProjectInfo:
    root = Path(directory).resolve()
    has_git = (root / ".git").exists()
    return ProjectInfo(
        directory=str(root),
        name=root.name or str(root),
        vcs="git" if has_git else "none",
        has_git=has_git,
        config_path=config_path,
        bootstrap_commands=_detect_bootstrap_commands(root),
    )


def _detect_bootstrap_commands(root: Path) -> list[str]:
    commands: list[str] = []
    if (root / "package.json").exists():
        commands.append("npm install")
    if (root / "pnpm-lock.yaml").exists():
        commands.append("pnpm install")
    if (root / "pyproject.toml").exists():
        commands.append("python -m pip install -e .")
    elif (root / "requirements.txt").exists():
        commands.append("python -m pip install -r requirements.txt")
    return commands
