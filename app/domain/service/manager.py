from __future__ import annotations

import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from app.domain.service.client import LocalServiceClient, ServiceClientError


class LocalServiceManager:
    def __init__(self, base_url: str, config_path: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.config_path = config_path

    def ensure_running(self, *, auto_start: bool = True, timeout_seconds: float = 8.0) -> bool:
        client = LocalServiceClient(self.base_url)
        try:
            client.health()
            return False
        except ServiceClientError:
            if not auto_start:
                raise

        host, port = _parse_host_port(self.base_url)
        command = [sys.executable, str(_main_path()), "serve", "--host", host, "--port", str(port)]
        if self.config_path:
            command.extend(["--config", self.config_path])
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            try:
                client.health()
                return True
            except ServiceClientError:
                time.sleep(0.25)
        raise ServiceClientError(f"service unavailable after auto-start attempt: {self.base_url}")


def _parse_host_port(base_url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


def _main_path() -> Path:
    return Path(__file__).resolve().parents[3] / "main.py"
