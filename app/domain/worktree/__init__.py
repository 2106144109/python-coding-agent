from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from app.domain.runtime.events import get_runtime_event_broker


WorktreeStatus = Literal["created", "ready", "failed"]


class WorktreeInfo(BaseModel):
    name: str
    branch: str
    directory: str
    status: WorktreeStatus = "created"
    bootstrap_command: str | None = None
    bootstrap_exit_code: int | None = None
    bootstrap_stdout: str | None = None
    bootstrap_stderr: str | None = None


class WorktreeManager:
    def __init__(self, workspace: Path, session_root: Path) -> None:
        self.workspace = workspace.resolve()
        self.root = (session_root / "_worktrees").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.events = get_runtime_event_broker()

    def list(self) -> list[WorktreeInfo]:
        items: list[WorktreeInfo] = []
        for path in sorted(self.root.iterdir()) if self.root.exists() else []:
            if not path.is_dir():
                continue
            items.append(self._load_info(path))
        return items

    def create(self, name: str | None = None, *, bootstrap_command: str | None = None) -> WorktreeInfo:
        slug = _slugify(name or f"wt-{uuid.uuid4().hex[:6]}")
        target = self.root / slug
        if target.exists():
            raise FileExistsError(f"worktree already exists: {slug}")
        if _has_git(self.workspace):
            _git_worktree_add(self.workspace, target, f"opencode/{slug}")
        else:
            shutil.copytree(self.workspace, target, dirs_exist_ok=False, ignore=shutil.ignore_patterns(".agent_sessions", "__pycache__"))
        info = WorktreeInfo(name=slug, branch=f"opencode/{slug}", directory=str(target.resolve()))
        self._save_info(target, info)
        self.events.publish("worktree.created", worktree=info.model_dump())
        return self._bootstrap(target, info, bootstrap_command)

    def remove(self, name: str) -> bool:
        target = self.root / name
        if not target.exists():
            return False
        if _has_git(self.workspace):
            _git_worktree_remove(self.workspace, target, f"opencode/{name}")
        else:
            shutil.rmtree(target, ignore_errors=True)
        self.events.publish("worktree.deleted", name=name)
        return True

    def reset(self, name: str, *, bootstrap_command: str | None = None) -> WorktreeInfo:
        target = self.root / name
        if not target.exists():
            raise FileNotFoundError(f"unknown worktree: {name}")
        previous = self._load_info(target)
        if _has_git(self.workspace):
            subprocess.run(["git", "reset", "--hard"], cwd=str(target), check=True, capture_output=True, text=True)
            subprocess.run(["git", "clean", "-fdx"], cwd=str(target), check=True, capture_output=True, text=True)
        else:
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(self.workspace, target, dirs_exist_ok=False, ignore=shutil.ignore_patterns(".agent_sessions", "__pycache__"))
        info = WorktreeInfo(
            name=name,
            branch=f"opencode/{name}",
            directory=str(target.resolve()),
            bootstrap_command=previous.bootstrap_command,
        )
        self._save_info(target, info)
        self.events.publish("worktree.reset", worktree=info.model_dump())
        return self._bootstrap(target, info, bootstrap_command or previous.bootstrap_command)

    def _bootstrap(self, target: Path, info: WorktreeInfo, bootstrap_command: str | None) -> WorktreeInfo:
        command = (bootstrap_command or "").strip()
        if not command:
            ready = info.model_copy(update={"status": "ready"})
            self._save_info(target, ready)
            self.events.publish("worktree.ready", worktree=ready.model_dump())
            return ready
        self.events.publish("worktree.bootstrap.started", worktree=info.model_dump(), command=command)
        completed = subprocess.run(
            command,
            cwd=str(target),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=True,
        )
        updated = info.model_copy(
            update={
                "bootstrap_command": command,
                "bootstrap_exit_code": completed.returncode,
                "bootstrap_stdout": completed.stdout,
                "bootstrap_stderr": completed.stderr,
                "status": "ready" if completed.returncode == 0 else "failed",
            }
        )
        self._save_info(target, updated)
        if completed.returncode == 0:
            self.events.publish("worktree.ready", worktree=updated.model_dump())
            return updated
        self.events.publish("worktree.failed", worktree=updated.model_dump(), error=completed.stderr or completed.stdout)
        return updated

    def _metadata_path(self, directory: Path) -> Path:
        return directory / ".coding-agent-worktree.json"

    def _load_info(self, directory: Path) -> WorktreeInfo:
        metadata_path = self._metadata_path(directory)
        if metadata_path.exists():
            return WorktreeInfo.model_validate(json.loads(metadata_path.read_text(encoding="utf-8")))
        return WorktreeInfo(
            name=directory.name,
            branch=f"opencode/{directory.name}",
            directory=str(directory.resolve()),
        )

    def _save_info(self, directory: Path, info: WorktreeInfo) -> None:
        self._metadata_path(directory).write_text(info.model_dump_json(indent=2), encoding="utf-8")


def _has_git(path: Path) -> bool:
    return (path / ".git").exists()


def _git_worktree_add(workspace: Path, target: Path, branch: str) -> None:
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(target)],
        cwd=str(workspace),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "-B", branch],
        cwd=str(target),
        check=True,
        capture_output=True,
        text=True,
    )


def _git_worktree_remove(workspace: Path, target: Path, branch: str) -> None:
    subprocess.run(
        ["git", "worktree", "remove", "--force", str(target)],
        cwd=str(workspace),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "branch", "-D", branch],
        cwd=str(workspace),
        check=False,
        capture_output=True,
        text=True,
    )


def _slugify(value: str) -> str:
    lowered = value.strip().lower()
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in lowered)
    collapsed = "-".join(part for part in cleaned.replace("_", "-").split("-") if part)
    return collapsed or f"wt-{uuid.uuid4().hex[:6]}"
