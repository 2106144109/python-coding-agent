from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app.config import RunResult, SandboxConfig


@dataclass
class SandboxExecutionResult:
    run: RunResult
    backend: str
    timed_out: bool = False
    container_name: str | None = None


class CommandExecutor(Protocol):
    backend_name: str

    def run(self, command: str, workspace: Path, timeout_seconds: int) -> SandboxExecutionResult: ...


class HostCommandExecutor:
    """Executes shell commands directly on the host OS (PowerShell on Windows, sh on POSIX)."""

    backend_name = "host"

    def run(self, command: str, workspace: Path, timeout_seconds: int) -> SandboxExecutionResult:
        shell_cmd = ["powershell", "-NoProfile", "-Command", command] if os.name == "nt" else ["/bin/sh", "-lc", command]
        try:
            completed = subprocess.run(
                shell_cmd,
                cwd=str(workspace),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
            return SandboxExecutionResult(
                run=RunResult(
                    command=command,
                    returncode=completed.returncode,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                ),
                backend=self.backend_name,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return SandboxExecutionResult(
                run=RunResult(
                    command=command,
                    returncode=124,
                    stdout=stdout,
                    stderr=(stderr + f"\nCommand timed out after {timeout_seconds}s.").strip(),
                ),
                backend=self.backend_name,
                timed_out=True,
            )


class DockerSandboxExecutor:
    """Executes commands inside an ephemeral, hardened Docker container.

    Security guardrails applied by default:
    - --network none: prevents secret exfiltration / unauthorized outbound calls
    - --memory / --cpus: bounds resource exhaustion
    - --pids-limit: stops fork bombs from starving the host kernel
    - --cap-drop ALL + --security-opt no-new-privileges: drops Linux capabilities
    - --read-only + bounded /tmp tmpfs: keeps rootfs immutable outside workspace
    - Timeout force-kills and removes the container via `docker rm -f`
    """

    backend_name = "docker"

    def __init__(self, config: SandboxConfig) -> None:
        self.config = config

    def is_available(self) -> bool:
        if shutil.which("docker") is None:
            return False
        try:
            completed = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return completed.returncode == 0
        except Exception:
            return False

    def build_docker_command(self, command: str, workspace: Path, container_name: str) -> list[str]:
        mount_path = self.config.workspace_mount
        resolved_ws = str(workspace.resolve())
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--network",
            self.config.network_mode,
            "--memory",
            self.config.memory_limit,
            "--cpus",
            self.config.cpu_limit,
            "--pids-limit",
            str(self.config.pids_limit),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
        ]
        if self.config.read_only_root:
            cmd.extend(["--read-only", "--tmpfs", self.config.tmpfs_mount])
        effective_command = (
            f"{self.config.env_setup_command} || exit 125\n{command}"
            if self.config.env_setup_command
            else command
        )
        cmd.extend(
            [
                "-v",
                f"{resolved_ws}:{mount_path}",
                "-w",
                mount_path,
                self.config.docker_image,
                self.config.shell_executable,
                "-lc",
                effective_command,
            ]
        )
        return cmd

    def run(self, command: str, workspace: Path, timeout_seconds: int) -> SandboxExecutionResult:
        if not self.is_available():
            if self.config.fallback_to_host:
                return HostCommandExecutor().run(command, workspace, timeout_seconds)
            return SandboxExecutionResult(
                run=RunResult(
                    command=command,
                    returncode=125,
                    stdout="",
                    stderr=(
                        "Docker sandbox is enabled but Docker daemon is unavailable. "
                        "Start Docker Desktop or set sandbox.backend='host' / sandbox.fallback_to_host=true."
                    ),
                ),
                backend=self.backend_name,
            )

        container_name = f"coding-agent-sbx-{uuid.uuid4().hex[:10]}"
        docker_cmd = self.build_docker_command(command, workspace, container_name)
        try:
            completed = subprocess.run(
                docker_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
            return SandboxExecutionResult(
                run=RunResult(
                    command=command,
                    returncode=completed.returncode,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                ),
                backend=self.backend_name,
                container_name=container_name,
            )
        except subprocess.TimeoutExpired as exc:
            self._force_remove_container(container_name)
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return SandboxExecutionResult(
                run=RunResult(
                    command=command,
                    returncode=124,
                    stdout=stdout,
                    stderr=(stderr + f"\nSandbox container {container_name} timed out after {timeout_seconds}s and was terminated.").strip(),
                ),
                backend=self.backend_name,
                timed_out=True,
                container_name=container_name,
            )

    def _force_remove_container(self, container_name: str) -> None:
        try:
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except Exception:
            pass


def build_command_executor(config: SandboxConfig) -> CommandExecutor:
    if config.backend == "docker":
        return DockerSandboxExecutor(config)
    return HostCommandExecutor()


__all__ = [
    "CommandExecutor",
    "DockerSandboxExecutor",
    "HostCommandExecutor",
    "SandboxExecutionResult",
    "build_command_executor",
]
