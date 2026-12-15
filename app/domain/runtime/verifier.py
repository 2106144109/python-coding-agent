from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.agents import get_agent_profile
from app.config import AgentConfig
from app.domain.provider import LLMClient
from app.domain.runtime.budget import TokenBudget
from app.domain.runtime.candidate_state import (
    CandidatePatchTracker,
    CandidatePatchVersion,
    FailureEvidenceRecord,
    _command_fingerprint,
)
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from app.session_compaction import ContextBudgetHook

VERDICT_VALUES = ("PASS", "FAIL", "UNCERTAIN")
FAILURE_TYPES = (
    "none",
    "missing_edge_case",
    "spec_mismatch",
    "regression",
    "incomplete_fix",
    "weakened_test",
    "runtime_crash",
    "wrong_localization",
    "insufficient_evidence",
    "insufficient_budget",
    "unparsed",
)

_ISOLATED_COPY_IGNORES = (
    ".git",
    ".agent_sessions",
    ".swebench_agent_sessions",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".venv",
    "venv",
    "node_modules",
)


@dataclass
class VerifierVerdict:
    verdict: Literal["PASS", "FAIL", "UNCERTAIN"]
    failure_type: str = "none"
    evidence: str = ""
    failed_test: str = ""
    suggestion: str = ""
    checks: dict[str, str] = field(default_factory=dict)
    dismissed_failure_ids: list[dict[str, str]] = field(default_factory=list)
    trigger_reason: str = ""
    candidate_version: int = 0
    candidate_patch_id: str = ""
    verifier_session_id: str = ""
    raw_response: str = ""
    workspace_tamper_reverted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VerifierRunSummary:
    verifier_mode: str = "off"
    invoked: bool = False
    trigger_reason: str | None = None
    pre_verifier_version: int | None = None
    pre_verifier_patch_id: str | None = None
    pre_verifier_diff: str = ""
    verdict: Literal["PASS", "FAIL", "UNCERTAIN"] | None = None
    failure_type: str | None = None
    evidence: str = ""
    failed_test: str = ""
    suggestion: str = ""
    checks: dict[str, str] = field(default_factory=dict)
    dismissed_failure_ids: list[dict[str, str]] = field(default_factory=list)
    verifier_session_id: str | None = None
    workspace_tamper_reverted: bool = False
    risk_recorded: bool = False
    repair_attempted: bool = False
    repair_outcome: str | None = None
    rolled_back: bool = False
    final_version: int | None = None
    final_patch_id: str | None = None
    repair_verification: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_diff: bool = True) -> dict[str, Any]:
        data = asdict(self)
        if not include_diff:
            data.pop("pre_verifier_diff", None)
        return data


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    # 1. Direct JSON object
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # 2. Fenced ```json ... ``` block (prefer last block)
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    for block in reversed(fenced):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    # 3. Balanced brace scan from the end (handles prose before/after JSON)
    depth = 0
    end_idx = -1
    for idx in range(len(text) - 1, -1, -1):
        ch = text[idx]
        if ch == "}":
            if depth == 0:
                end_idx = idx
            depth += 1
        elif ch == "{":
            depth -= 1
            if depth == 0 and end_idx != -1:
                candidate = text[idx : end_idx + 1]
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict) and "verdict" in parsed:
                        return parsed
                except json.JSONDecodeError:
                    end_idx = -1
            elif depth < 0:
                depth = 0
                end_idx = -1
    return None


def parse_verifier_verdict(
    raw_text: str,
    *,
    trigger_reason: str,
    candidate: CandidatePatchVersion,
    verifier_session_id: str = "",
    has_unresolved_historical_failures: bool = False,
) -> VerifierVerdict:
    """Parse structured JSON output from the Verifier and enforce 'no evidence -> no FAIL'."""
    parsed = _extract_json_object(raw_text)
    if parsed is None:
        return VerifierVerdict(
            verdict="UNCERTAIN",
            failure_type="unparsed",
            evidence="Verifier output did not contain a valid JSON verdict object.",
            trigger_reason=trigger_reason,
            candidate_version=candidate.version,
            candidate_patch_id=candidate.patch_id,
            verifier_session_id=verifier_session_id,
            raw_response=(raw_text or "")[-2000:],
        )

    raw_verdict = str(parsed.get("verdict", "")).strip().upper()
    if raw_verdict not in VERDICT_VALUES:
        raw_verdict = "UNCERTAIN"

    failure_type = str(parsed.get("failure_type", "none") or "none").strip()
    evidence = str(parsed.get("evidence", "") or "").strip()
    failed_test = str(parsed.get("failed_test", "") or "").strip()
    suggestion = str(parsed.get("suggestion", "") or "").strip()

    raw_checks = parsed.get("checks")
    checks: dict[str, str] = {}
    if isinstance(raw_checks, dict):
        for k, v in raw_checks.items():
            checks[str(k)] = str(v)

    dismissed: list[dict[str, str]] = []
    raw_dismissed = parsed.get("dismissed_failure_ids")
    if isinstance(raw_dismissed, list):
        for item in raw_dismissed:
            if isinstance(item, dict) and item.get("evidence_id"):
                dismissed.append(
                    {
                        "evidence_id": str(item["evidence_id"]).strip(),
                        "reason": str(item.get("reason", "") or "").strip(),
                    }
                )
            elif isinstance(item, str) and item.strip():
                dismissed.append({"evidence_id": item.strip(), "reason": "Dismissed by Verifier."})

    # Hard guard: FAIL requires reproducible evidence (failed test, concrete evidence, or unresolved historical failure)
    if raw_verdict == "FAIL" and not evidence and not failed_test and not has_unresolved_historical_failures:
        raw_verdict = "UNCERTAIN"
        failure_type = "insufficient_evidence"
        evidence = "Downgraded FAIL to UNCERTAIN because no reproducible evidence or failed_test was provided."

    if raw_verdict == "PASS" and not failure_type:
        failure_type = "none"

    return VerifierVerdict(
        verdict=raw_verdict,  # type: ignore[arg-type]
        failure_type=failure_type,
        evidence=evidence,
        failed_test=failed_test,
        suggestion=suggestion,
        checks=checks,
        dismissed_failure_ids=dismissed,
        trigger_reason=trigger_reason,
        candidate_version=candidate.version,
        candidate_patch_id=candidate.patch_id,
        verifier_session_id=verifier_session_id,
        raw_response=(raw_text or "")[-2000:],
    )


class VerifierTriggerEvaluator:
    """Evaluates the 5 controlled trigger conditions for invoking Verifier / Self-Reflection.

    All conditions share a single per-task invocation cap (`verifier_max_invocations`, default 1)
    and require a non-empty candidate diff.
    """

    def __init__(self, config: AgentConfig) -> None:
        self.config = config

    def evaluate_normal_submit(
        self,
        *,
        tracker: CandidatePatchTracker | None,
        invocations_used: int,
    ) -> str | None:
        if self.config.verifier_mode == "off" or tracker is None:
            return None
        if invocations_used >= self.config.verifier_max_invocations:
            return None
        latest = tracker.latest_version
        if latest is None or not latest.diff_text.strip():
            return None
        return "normal_submit"

    def evaluate_mid_run(
        self,
        *,
        tracker: CandidatePatchTracker | None,
        invocations_used: int,
        token_budget: TokenBudget | None,
        last_call_tokens: int,
        remaining_steps_eff: int,
    ) -> str | None:
        if self.config.verifier_mode == "off" or tracker is None:
            return None
        if invocations_used >= self.config.verifier_max_invocations:
            return None
        latest = tracker.latest_version
        if latest is None or not latest.diff_text.strip():
            return None

        # 1. Blind edit streak: N consecutive edit steps without any validation run
        if tracker.consecutive_edit_steps_without_validation >= self.config.verifier_blind_edit_steps:
            return "blind_edit_streak"

        # 2. Debug stagnation: N consecutive post-edit bash turns lacking effective progress
        bash_thresh = self.config.verifier_stagnation_bash_turns
        if tracker.consecutive_bash_turns_since_last_edit >= bash_thresh:
            recent_bash = [t for t in tracker.all_tests if t.tool in {"bash", "run_shell"}][-bash_thresh:]
            all_passing_suites = len(recent_bash) >= bash_thresh and all(
                t.kind == "test_suite" and t.passed for t in recent_bash
            )
            if not all_passing_suites or tracker.has_unresolved_failures():
                return "debug_stagnation"

        # 3. Budget reserve: projected remaining tokens after next call drops below reserve threshold
        if (
            self.config.verifier_budget_reserve_tokens > 0
            and token_budget is not None
            and token_budget.token_limit_enabled
        ):
            rem = token_budget.remaining
            if rem is not None and rem > 0:
                eff_reserve = (
                    self.config.verifier_budget_reserve_tokens
                    if self.config.verifier_budget_reserve_tokens < token_budget.max_total_tokens
                    else max(1, token_budget.max_total_tokens // 5)
                )
                projected = rem - max(0, int(last_call_tokens or 0))
                if projected < eff_reserve:
                    return "budget_reserve"

        # 4. Step reserve: remaining executable steps close to repair lower bound
        if self.config.verifier_step_reserve > 0 and 0 < remaining_steps_eff <= self.config.verifier_step_reserve:
            return "step_reserve"

        return None


def _format_failure_evidences_block(evidences: list[FailureEvidenceRecord]) -> str:
    if not evidences:
        return "None."
    lines: list[str] = []
    for ev in evidences:
        lines.append(
            f"- [{ev.evidence_id}] (status={ev.status}, v{ev.candidate_version}, step={ev.step}, kind={ev.kind}, rc={ev.returncode})\n"
            f"  command: {ev.command}\n"
            f"  failure: {ev.failure_summary[:500]}"
        )
    return "\n".join(lines)


def _format_tests_run_block(candidate: CandidatePatchVersion) -> str:
    if not candidate.tests_run:
        return "No verification commands executed on this candidate version yet."
    lines: list[str] = []
    for t in candidate.tests_run[-10:]:
        status = "PASS" if t.passed else "FAIL"
        lines.append(f"- step {t.step} [{status}] ({t.kind}, rc={t.returncode}): {t.command}")
    return "\n".join(lines)


def build_verifier_prompt(
    *,
    original_request: str,
    candidate: CandidatePatchVersion,
    unresolved_failures: list[FailureEvidenceRecord],
    trigger_reason: str,
) -> str:
    diff_excerpt = candidate.diff_text
    if len(diff_excerpt) > 16000:
        diff_excerpt = diff_excerpt[:16000] + "\n... [diff truncated]"
    return "\n".join(
        [
            f"# Independent Verification Request (trigger={trigger_reason}, candidate=v{candidate.version}, patch_id={candidate.patch_id})",
            "",
            "## 1. Original Issue / User Request",
            original_request.strip(),
            "",
            "## 2. Candidate Patch Diff (Read-Only Snapshot)",
            f"Changed files: {', '.join(candidate.changed_files) or 'none'}",
            "```diff",
            diff_excerpt.strip() or "<empty diff>",
            "```",
            "",
            "## 3. Tests Executed on Current Candidate",
            _format_tests_run_block(candidate),
            "",
            "## 4. Preserved Historical Failure Evidence (Unresolved)",
            "Any previously failed assertion/test below MUST NOT be ignored simply because a different test passed.",
            "Re-run each unresolved command below against the current workspace. If a historical test itself was malformed/invalid, explain why in `dismissed_failure_ids`.",
            _format_failure_evidences_block(unresolved_failures),
            "",
            "## 5. Mandatory Five-Point Verification Checklist",
            "1. **Requirement consistency**: Compare the patch and actual output literally (including exact strings, whitespace, and newlines) against every specification and example in the original issue.",
            "2. **Independent boundary & negative tests**: Run targeted read-only Python checks (e.g. `python -c` or a single-call `/tmp/verify.py` script) covering empty values, composite/multi-field cases, distinct object instances, negative cases, and edge states — never just the happy path.",
            "3. **Regression check**: Run the relevant repository test suite (`pytest` / `./tests/runtests.py` / `unittest`) WITHOUT piping through `tail`/`head` that mask non-zero exit codes.",
            "4. **Historical failure evidence audit**: Re-run unresolved historical failing commands above to rule out test weakening or false passes.",
            "5. **Fix completeness**: Inspect callers/related modules to ensure no cross-file or cross-module omission, hardcoding, or unrelated edits.",
            "",
            "## 6. Hard Constraints, Efficiency & Output Format",
            "- You are READ-ONLY: do NOT edit repository source files or access hidden official test suites.",
            "- NEVER run `git` commands (`git diff`/`git status` fail in Docker; the full candidate diff is already shown above).",
            "- Be step- and token-efficient (finish in 3–5 steps): inspect the diff/code, run 1–2 combined verification bash calls, and return your final JSON verdict immediately once evidence is clear.",
            "- Only output `verdict: \"FAIL\"` when you have reproducible failure evidence (`failed_test` + concrete `evidence`) or a clear source-line specification contradiction.",
            "- Scope discipline: only return `FAIL` for defects that directly violate the original issue specification, break existing repository tests, or fail valid preserved failure evidence — do NOT invent out-of-scope feature requests beyond the issue.",
            "- In `failed_test`, write either an exact self-contained runnable command (NEVER use `...` placeholders or ellipses) or a pytest/unittest test name.",
            "- If uncertain or lacking conclusive evidence, output `verdict: \"UNCERTAIN\"`.",
            "- Respond at the end with ONLY a single JSON object matching this exact schema:",
            "```json",
            "{",
            '  "verdict": "PASS | FAIL | UNCERTAIN",',
            '  "failure_type": "none | missing_edge_case | spec_mismatch | regression | incomplete_fix | weakened_test | runtime_crash | wrong_localization",',
            '  "evidence": "concrete reproducible failure output or concise proof of verification",',
            '  "failed_test": "exact failing command or test identifier (empty string if PASS/UNCERTAIN)",',
            '  "suggestion": "targeted actionable fix recommendation (empty string if PASS)",',
            '  "checks": {',
            '    "requirement_consistency": "PASS | FAIL | UNCERTAIN",',
            '    "boundary_tests": "PASS | FAIL | UNCERTAIN",',
            '    "regression": "PASS | FAIL | UNCERTAIN",',
            '    "failure_evidence_review": "PASS | FAIL | UNCERTAIN",',
            '    "completeness": "PASS | FAIL | UNCERTAIN"',
            "  },",
            '  "dismissed_failure_ids": [{"evidence_id": "fe_X", "reason": "only if a historical test was invalid"}]',
            "}",
            "```",
        ]
    )


def build_self_reflect_prompt(
    *,
    candidate: CandidatePatchVersion,
    unresolved_failures: list[FailureEvidenceRecord],
    trigger_reason: str,
) -> str:
    diff_excerpt = candidate.diff_text
    if len(diff_excerpt) > 12000:
        diff_excerpt = diff_excerpt[:12000] + "\n... [diff truncated]"
    return "\n".join(
        [
            f"# Self-Reflection Audit (trigger={trigger_reason}, candidate=v{candidate.version}, patch_id={candidate.patch_id})",
            "Before finalizing, critically audit your own candidate patch without editing files in this step.",
            "",
            "## Current Candidate Diff",
            "```diff",
            diff_excerpt.strip() or "<empty diff>",
            "```",
            "",
            "## Unresolved Historical Failure Evidence",
            _format_failure_evidences_block(unresolved_failures),
            "",
            "Check: (1) requirement consistency, (2) edge/negative cases, (3) regressions, (4) unresolved historical failures (no test weakening), (5) cross-file completeness.",
            "Output ONLY a single JSON object with keys: verdict (PASS|FAIL|UNCERTAIN), failure_type, evidence, failed_test, suggestion, checks, dismissed_failure_ids.",
            "Only return FAIL with concrete reproducible evidence; otherwise return PASS or UNCERTAIN.",
        ]
    )


def build_repair_feedback_prompt(
    *,
    verdict: VerifierVerdict,
    unresolved_failures: list[FailureEvidenceRecord],
    repair_max_steps: int,
) -> str:
    lines = [
        f"# Targeted Feedback Repair (1 attempt, max {repair_max_steps} steps)",
        "The verification check rejected the current candidate patch with reproducible failure evidence.",
        "",
        f"- **Verdict**: {verdict.verdict}",
        f"- **Failure Type**: {verdict.failure_type}",
        f"- **Failed Test**: {verdict.failed_test or 'N/A'}",
        f"- **Evidence**: {verdict.evidence}",
        f"- **Suggestion**: {verdict.suggestion or 'Fix the root cause identified above.'}",
    ]
    if unresolved_failures:
        lines.extend(
            [
                "",
                "## Preserved Historical Failing Commands (MUST re-run verbatim without weakening)",
                _format_failure_evidences_block(unresolved_failures),
            ]
        )
    lines.extend(
        [
            "",
            "## Repair Instructions",
            "1. Make a targeted fix addressing the verified failure above (avoid unrelated refactors).",
            "2. Re-run the exact failed test(s) and historical failing command(s) above WITHOUT weakening assertions or masking exit codes via `| tail`/`| head`.",
            "3. Re-run the relevant repository regression tests.",
            "4. If the new fix does not improve verification, the runtime will automatically roll back to the previous candidate patch.",
            "5. Provide a concise final summary once verified.",
        ]
    )
    return "\n".join(lines)


def _count_workspace_files(workspace: Path, limit: int = 501) -> int:
    count = 0
    ignore_set = set(_ISOLATED_COPY_IGNORES)
    for root, dirnames, filenames in __import__("os").walk(workspace):
        dirnames[:] = [d for d in dirnames if d not in ignore_set]
        count += len(filenames)
        if count >= limit:
            return count
    return count


def _create_isolated_workspace_copy(workspace: Path) -> Path:
    temp_root = Path(tempfile.mkdtemp(prefix="coding-agent-verifier-ws-"))
    dest = temp_root / "workspace"
    shutil.copytree(
        workspace,
        dest,
        ignore=shutil.ignore_patterns(*_ISOLATED_COPY_IGNORES),
        symlinks=True,
    )
    return dest


class IndependentVerifier:
    """Runs an isolated, read-only Verifier agent sharing the parent's unified TokenBudget."""

    def __init__(
        self,
        config: AgentConfig,
        llm: LLMClient,
        sessions: SessionStore,
        *,
        token_budget: TokenBudget | None = None,
        confirm_policy: str = "never",
    ) -> None:
        self.config = config
        self.llm = llm
        self.sessions = sessions
        self.token_budget = token_budget
        self.confirm_policy = confirm_policy

    def verify(
        self,
        *,
        parent_session_id: str,
        original_request: str,
        candidate: CandidatePatchVersion,
        tracker: CandidatePatchTracker,
        trigger_reason: str,
    ) -> VerifierVerdict:
        verifier_session_id = f"{parent_session_id}__verifier_v{candidate.version}"
        unresolved = tracker.unresolved_failures()

        if self.token_budget is not None and self.token_budget.exhausted:
            return VerifierVerdict(
                verdict="UNCERTAIN",
                failure_type="insufficient_budget",
                evidence="Skipped independent Verifier because shared cumulative budget is already exhausted.",
                trigger_reason=trigger_reason,
                candidate_version=candidate.version,
                candidate_patch_id=candidate.patch_id,
                verifier_session_id=verifier_session_id,
            )

        isolated_copy_root: Path | None = None
        verify_workspace = self.config.resolved_workspace
        if (
            self.config.verifier_isolated_workspace
            and self.config.sandbox.backend == "host"
            and _count_workspace_files(verify_workspace, limit=501) <= 500
        ):
            try:
                verify_workspace = _create_isolated_workspace_copy(self.config.resolved_workspace)
                isolated_copy_root = verify_workspace.parent
            except Exception:
                verify_workspace = self.config.resolved_workspace
                isolated_copy_root = None

        verifier_disabled = sorted(
            set(self.config.disabled_tools)
            | {"write_file", "edit", "multiedit", "preview_patch", "apply_patch", "revert_patch", "task"}
        )
        verifier_config = self.config.model_copy(
            update={
                "agent_name": "verifier",
                "workspace_dir": verify_workspace,
                "session_dir": self.config.resolved_session_dir,
                "max_turns": max(1, self.config.verifier_max_steps),
                "strict_visible_tools": True,
                "disabled_tools": verifier_disabled,
                "enable_evidence_gating": False,
                "require_post_edit_validation": False,
                "enable_candidate_patch_tracking": False,
                "verifier_mode": "off",
                "stream_output": False,
            }
        )
        verifier_profile = get_agent_profile(verifier_config, "verifier").model_copy(
            update={"max_steps": max(1, self.config.verifier_max_steps)}
        )
        # Use build mode for bash so read-only /tmp verification scripts and python heredocs are not falsely
        # blocked by plan-mode shell regexes; write tools remain triple-locked (invisible + disabled + denied),
        # and workspace integrity is byte-verified via isolated copy + restore_workspace_integrity().
        verifier_tools = ToolRegistry(
            verifier_config,
            confirm_policy=self.confirm_policy,
            confirm_callback=None,
            session_mode="build",
        )
        verifier_tools.agent_profile = verifier_profile
        verifier_tools.token_budget = self.token_budget

        verifier_hooks: list[Any] = []
        if verifier_config.enable_context_compaction:
            verifier_hooks.append(
                ContextBudgetHook(
                    self.sessions,
                    context_window_tokens=verifier_config.context_window_tokens,
                    trigger_ratio=verifier_config.compaction_trigger_ratio,
                    max_compactions_per_run=verifier_config.max_compactions_per_run,
                )
            )
        from app.domain.observability import TraceHook
        from app.domain.runtime.processor import SessionProcessor

        verifier_hooks.append(TraceHook(trace_dir=verifier_config.resolved_session_dir / "traces"))

        child_record = self.sessions.load_record(verifier_session_id)
        child_record.info.agent_name = "verifier"
        child_record.info.parent_session_id = parent_session_id
        child_record.info.mode = "plan"
        self.sessions.save_record(verifier_session_id, child_record)

        processor = SessionProcessor(
            verifier_config,
            self.llm,
            verifier_tools,
            self.sessions,
            verifier_profile,
            hooks=verifier_hooks,
            max_parallel_tools=min(2, verifier_config.max_parallel_tools),
            token_budget=self.token_budget,
            candidate_tracker=None,
        )

        prompt_text = build_verifier_prompt(
            original_request=original_request,
            candidate=candidate,
            unresolved_failures=unresolved,
            trigger_reason=trigger_reason,
        )

        raw_output = ""
        try:
            raw_output = processor.run(
                request=prompt_text,
                session_id=verifier_session_id,
                previous_mode="build",
                active_mode="build",
                stream=False,
                on_text_delta=None,
            )
        except Exception as exc:
            return VerifierVerdict(
                verdict="UNCERTAIN",
                failure_type="runtime_crash",
                evidence=f"Independent Verifier raised an exception: {type(exc).__name__}: {exc}",
                trigger_reason=trigger_reason,
                candidate_version=candidate.version,
                candidate_patch_id=candidate.patch_id,
                verifier_session_id=verifier_session_id,
            )
        finally:
            verifier_tools.close()
            if isolated_copy_root is not None:
                shutil.rmtree(isolated_copy_root, ignore_errors=True)

        tampered = tracker.restore_workspace_integrity(candidate.version)
        verdict = parse_verifier_verdict(
            raw_output,
            trigger_reason=trigger_reason,
            candidate=candidate,
            verifier_session_id=verifier_session_id,
            has_unresolved_historical_failures=bool(unresolved),
        )
        verdict.workspace_tamper_reverted = tampered
        return verdict


def _looks_like_runnable_command(text: str) -> bool:
    cmd = (text or "").strip()
    if not cmd or "\n" in cmd or "..." in cmd:
        return False
    lowered = cmd.lower()
    if re.match(r"^(?:pytest|py\.test|python3?|./tests/runtests\.py|tests/runtests\.py|tox)\b", lowered):
        return True
    if (" -c " in lowered or " -m pytest" in lowered or " -m unittest" in lowered) and "python" in lowered:
        return True
    return False


def _resolve_runnable_failed_test(failed_test: str, tracker: CandidatePatchTracker) -> str | None:
    raw = (failed_test or "").strip()
    if not raw:
        return None
    if _looks_like_runnable_command(raw):
        return raw
    # Pytest node id like `tests/test_foo.py::test_bar` when pytest was observed in this repo
    if "::" in raw and ".py" in raw and any("pytest" in t.command.lower() for t in tracker.all_tests):
        return f"pytest {raw}"
    return None


def evaluate_repair_improvement(
    *,
    pre_version: CandidatePatchVersion,
    pre_unresolved_ids: set[str],
    verdict: VerifierVerdict,
    tracker: CandidatePatchTracker,
    tools: ToolRegistry,
    session_id: str,
    step: int,
) -> tuple[bool, str, dict[str, Any]]:
    """Deterministically re-run original failing evidence + regressions after repair and decide accept vs rollback."""
    latest = tracker.latest_version
    if latest is None or latest.version <= pre_version.version:
        return False, "no_edit_made", {"pre_version": pre_version.version, "post_version": latest.version if latest else None}
    if not latest.diff_text.strip():
        return False, "empty_diff_after_repair", {"pre_version": pre_version.version, "post_version": latest.version}
    if latest.patch_id == pre_version.patch_id:
        return False, "unchanged_patch_after_repair", {"pre_version": pre_version.version, "post_version": latest.version}

    already_ran_fps = {t.command_fingerprint for t in latest.tests_run}
    deterministic_runs: list[dict[str, Any]] = []

    def _run_bash_check(cmd: str, label: str) -> bool:
        fp = _command_fingerprint("bash", cmd)
        if fp in already_ran_fps:
            existing = next((t for t in reversed(latest.tests_run) if t.command_fingerprint == fp), None)
            passed = bool(existing.passed) if existing is not None else False
            deterministic_runs.append({"label": label, "command": cmd, "reused": True, "passed": passed})
            return passed
        was_locked = tools.tools_locked
        tools.tools_locked = False
        try:
            ctx = tools.make_context(session_id, [])
            res = tools.execute("bash", {"command": cmd}, ctx)
        finally:
            tools.tools_locked = was_locked
        raw_rc = res.metadata.get("returncode") if res.metadata else None
        rc = int(raw_rc) if isinstance(raw_rc, int) else (0 if res.ok else 1)
        test_rec, _ = tracker.record_verification_execution(
            step=step,
            tool="bash",
            command=cmd,
            tool_ok=res.ok,
            returncode=rc,
            output=res.content,
        )
        already_ran_fps.add(fp)
        deterministic_runs.append(
            {"label": label, "command": cmd, "reused": False, "passed": test_rec.passed, "returncode": rc}
        )
        return test_rec.passed

    # 1. Re-run every unresolved historical failure command verbatim
    for ev in list(tracker.unresolved_failures()):
        if ev.evidence_id in pre_unresolved_ids and ev.tool in {"bash", "run_shell"} and ev.command.strip():
            _run_bash_check(ev.command, f"historical_failure:{ev.evidence_id}")

    # 2. Re-run Verifier's failed_test if it is a runnable command
    verifier_cmd = _resolve_runnable_failed_test(verdict.failed_test, tracker)
    verifier_cmd_passed: bool | None = None
    if verifier_cmd is not None:
        verifier_cmd_passed = _run_bash_check(verifier_cmd, "verifier_failed_test")

    # 3. Re-run up to 3 previously passing repository test_suite commands for regression check
    prior_passing_suites: list[str] = []
    seen_suite_fps: set[str] = set()
    for t in reversed(tracker.all_tests):
        if t.candidate_version <= pre_version.version and t.kind == "test_suite" and t.passed and t.tool in {"bash", "run_shell"}:
            if t.command_fingerprint not in seen_suite_fps:
                seen_suite_fps.add(t.command_fingerprint)
                prior_passing_suites.append(t.command)
                if len(prior_passing_suites) >= 3:
                    break
    regression_results: list[bool] = []
    for suite_cmd in prior_passing_suites:
        regression_results.append(_run_bash_check(suite_cmd, "regression_suite"))

    post_tests = list(latest.tests_run)
    post_failures = [t for t in post_tests if not t.passed and t.kind in {"test_suite", "assert_probe", "script_probe"}]
    post_passes = [t for t in post_tests if t.passed and t.kind in {"test_suite", "assert_probe", "script_probe"}]
    remaining_pre_unresolved = [
        ev.evidence_id for ev in tracker.unresolved_failures() if ev.evidence_id in pre_unresolved_ids
    ]

    details: dict[str, Any] = {
        "pre_version": pre_version.version,
        "post_version": latest.version,
        "pre_patch_id": pre_version.patch_id,
        "post_patch_id": latest.patch_id,
        "deterministic_runs": deterministic_runs,
        "remaining_pre_unresolved": remaining_pre_unresolved,
        "verifier_cmd_passed": verifier_cmd_passed,
        "post_test_pass_count": len(post_passes),
        "post_test_fail_count": len(post_failures),
    }

    if post_failures:
        return False, "post_repair_verification_failed", details
    if remaining_pre_unresolved:
        return False, "unresolved_historical_failures_remain", details
    if verifier_cmd_passed is False:
        return False, "verifier_failed_test_still_failing", details
    if regression_results and not all(regression_results):
        return False, "regression_suite_failed", details
    if not post_passes:
        return False, "no_passing_verification_on_repair", details
    return True, "verification_improved", details


__all__ = [
    "IndependentVerifier",
    "VerifierRunSummary",
    "VerifierTriggerEvaluator",
    "VerifierVerdict",
    "build_repair_feedback_prompt",
    "build_self_reflect_prompt",
    "build_verifier_prompt",
    "evaluate_repair_improvement",
    "parse_verifier_verdict",
]
