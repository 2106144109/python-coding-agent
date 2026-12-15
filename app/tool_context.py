from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.agents import AgentProfile
from app.config import EvidenceState, SandboxConfig
from app.truncation import TruncationManager


@dataclass
class ToolContext:
    session_id: str
    agent_name: str
    session_mode: Literal["build", "plan"]
    workspace: Path
    session_root: Path
    messages: list[dict[str, Any]]
    agent_profile: AgentProfile
    confirm_policy: str
    command_timeout_seconds: int
    max_output_chars: int
    truncation: TruncationManager
    evidence: EvidenceState
    execute_tool: Any = None
    persist_evidence: Any = None
    is_concurrency_safe: Any = None
    token_budget: Any = None
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    metadata: dict[str, Any] = field(default_factory=dict)

    def update_metadata(self, **values: Any) -> None:
        self.metadata.update(values)

    def truncate_output(self, tool_name: str, content: str, suffix: str = "txt") -> str:
        result = self.truncation.truncate_text(
            content=content,
            limit=self.max_output_chars,
            session_id=self.session_id,
            tool_name=tool_name,
            suffix=suffix,
        )
        if result.truncated:
            self.update_metadata(
                truncated=True,
                original_chars=result.original_chars,
                preview_chars=result.preview_chars,
                full_output_path=str(result.stored_path) if result.stored_path else None,
            )
        return result.content

    def save_evidence(self, evidence: EvidenceState) -> EvidenceState:
        self.evidence = evidence
        if callable(self.persist_evidence):
            saved = self.persist_evidence(evidence)
            if isinstance(saved, EvidenceState):
                self.evidence = saved
        return self.evidence
