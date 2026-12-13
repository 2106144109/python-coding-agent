from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.agents import PermissionRule


class PermissionError(Exception):
    pass


@dataclass
class PermissionDecision:
    permission: str
    action: Literal["allow", "ask", "deny"]
    pattern: str = "*"
    subject_type: str = "generic"
    reason: str | None = None


class WorkspaceGuard:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()

    def resolve_path(self, target: str) -> Path:
        candidate = (self.workspace / target).resolve()
        try:
            candidate.relative_to(self.workspace)
        except ValueError as exc:
            raise PermissionError(f"path escapes workspace: {candidate}") from exc
        return candidate

    def ensure_command_allowed(self, command: str) -> None:
        # Match destructive commands only at shell command boundaries (never inside words like "form" or "model").
        destructive_pattern = re.compile(
            r"(?:^|[;&|()\n]\s*|\bsudo\s+)(?:rm|rmdir|del|format|shutdown|restart-computer|stop-computer|remove-item)(?=$|\s|[;|&])"
        )
        if destructive_pattern.search(command.lower()):
            raise PermissionError("destructive shell commands are blocked in this prototype")


class PermissionEvaluator:
    def __init__(self, rules: list[PermissionRule], ask_callback=None) -> None:
        self.rules = list(rules)
        self.ask_callback = ask_callback

    def evaluate(
        self,
        permission: str,
        subject: str = "*",
        default: Literal["allow", "deny"] = "allow",
        subject_type: str = "generic",
    ) -> PermissionDecision:
        matches = [rule for rule in self.rules if self._matches(rule, permission=permission, subject=subject, subject_type=subject_type)]
        if not matches:
            return PermissionDecision(permission=permission, action=default, subject_type=subject_type)
        matched = sorted(matches, key=lambda item: self._specificity(item, permission, subject_type))[-1]
        return PermissionDecision(
            permission=permission,
            action=matched.action,
            pattern=matched.pattern,
            subject_type=matched.subject_type,
            reason=matched.reason,
        )

    def enforce(
        self,
        permission: str,
        subject: str = "*",
        default: Literal["allow", "deny"] = "allow",
        subject_type: str = "generic",
    ) -> PermissionDecision:
        decision = self.evaluate(permission, subject=subject, default=default, subject_type=subject_type)
        if decision.action == "allow":
            return decision
        if decision.action == "deny":
            reason = decision.reason or f"{permission} is denied by the current agent permission rules"
            raise PermissionError(f"{reason} (matched {decision.subject_type}:{decision.pattern})")
        if self.ask_callback is None:
            reason = decision.reason or f"{permission} requires approval, but no approval callback is available"
            raise PermissionError(f"{reason} (matched {decision.subject_type}:{decision.pattern})")
        prompt_lines = [
            f"Permission request: {permission}",
            f"Target: {subject}",
            f"Subject type: {decision.subject_type}",
            f"Pattern: {decision.pattern}",
        ]
        if decision.reason:
            prompt_lines.append(f"Reason: {decision.reason}")
        approved = self.ask_callback("\n".join(prompt_lines))
        if not approved:
            raise PermissionError(f"{permission} was rejected by the current approval policy")
        return decision

    def _matches(self, rule: PermissionRule, *, permission: str, subject: str, subject_type: str) -> bool:
        if rule.permission not in {permission, "*"}:
            return False
        if rule.subject_type not in {subject_type, "generic"}:
            return False
        return fnmatch.fnmatch(subject or "*", rule.pattern or "*")

    def _specificity(self, rule: PermissionRule, permission: str, subject_type: str) -> tuple[int, int, int]:
        permission_score = 1 if rule.permission == permission else 0
        subject_type_score = 1 if rule.subject_type == subject_type else 0
        pattern_score = 0 if rule.pattern == "*" else len(rule.pattern)
        return (permission_score, subject_type_score, pattern_score)
