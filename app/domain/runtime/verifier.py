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
    classify_verification_command,
    detect_verification_passed,
    is_grep_piped_command,
    strip_trailing_output_pipe,
)
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from app.message_v2 import ToolPart, ToolStateCompleted
from app.session_compaction import ContextBudgetHook

VerificationCategory = Literal[
    "core_defect_repro",
    "regression_suite",
    "exploratory_probe",
    "env_or_invalid_command",
]
RepairDecisionKind = Literal["ACCEPT", "REJECT", "UNCERTAIN"]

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
    observed_passing_suites: list[str] = field(default_factory=list)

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
    repair_decision: RepairDecisionKind | None = None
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
            "3. **Regression check (Spec-Change vs. Regression)**: Run the relevant repository test suite (`pytest` / `./tests/runtests.py` / `unittest`) WITHOUT piping through `| grep`/`| tail`/`| head` that mask non-zero exit codes. Before flagging a failing existing repository test as `regression`, inspect that test's assertion: if the test explicitly asserts the old/buggy behavior that the original issue asks to change, treat it as intentionally superseded by the new specification — do NOT flag it as a `regression` and do NOT tell the Builder to narrow or weaken the fix to satisfy the outdated assertion. Only flag `regression` when a test breaks behavior that must remain preserved under the new specification.",
            "4. **Historical failure evidence audit**: Re-run unresolved historical failing commands above to rule out test weakening or false passes.",
            "5. **Fix completeness (Root-Cause vs. Caller Workaround)**: Inspect callers, callees, and related modules to ensure no cross-file or cross-module omission, hardcoding, or unrelated edits. If the candidate patch only works around shared-state mutation or defective behavior in one caller/wrapper, inspect the underlying callee/core class referenced by the issue to verify whether the root fix belongs there instead, and point `suggestion` to the root cause.",
            "",
            "## 6. Hard Constraints, Efficiency & Output Format",
            "- You are READ-ONLY: do NOT edit repository source files or access hidden official test suites.",
            "- NEVER run `git` commands (`git diff`/`git status` fail in Docker; the full candidate diff is already shown above).",
            "- Be step- and token-efficient (finish in 3–5 steps): inspect the diff/code, run 1–2 combined verification bash calls, and return your final JSON verdict immediately once evidence is clear.",
            "- Only output `verdict: \"FAIL\"` when you have reproducible failure evidence (`failed_test` + concrete `evidence`) or a clear source-line specification contradiction.",
            "- Scope discipline: only return `FAIL` for defects that directly violate the original issue specification, break existing repository tests that must remain preserved under the new specification, or fail valid preserved failure evidence — do NOT invent out-of-scope feature requests beyond the issue, and do NOT flag existing tests as `regression` when they assert old behavior explicitly superseded by the issue.",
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
    if verdict.observed_passing_suites:
        suite_lines = [f"- `{cmd}`" for cmd in verdict.observed_passing_suites]
        lines.extend(
            [
                "",
                "## Previously Passing Regression Suites (MUST re-run after your fix)",
                "Run each command below verbatim WITHOUT piping through `| grep`/`| tail`/`| head` to confirm your fix introduces no regressions:",
                *suite_lines,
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
        verdict.observed_passing_suites = _extract_observed_passing_suites(
            self.sessions,
            verifier_session_id,
            limit=3,
        )
        return verdict


def _extract_observed_passing_suites(
    sessions: SessionStore,
    verifier_session_id: str,
    *,
    limit: int = 3,
) -> list[str]:
    """Extract passing test_suite commands executed by the independent Verifier."""
    try:
        record = sessions.load_record(verifier_session_id)
    except Exception:
        return []
    suites: list[str] = []
    seen_fps: set[str] = set()
    for msg in reversed(getattr(record, "messages", []) or []):
        for part in reversed(getattr(msg, "parts", []) or []):
            if not isinstance(part, ToolPart) or part.tool not in {"bash", "run_shell"}:
                continue
            state = part.state
            if not isinstance(state, ToolStateCompleted):
                continue
            raw_cmd = str((state.input or {}).get("command", "") or "").strip()
            if not raw_cmd or "\n" in raw_cmd or "..." in raw_cmd:
                continue
            if classify_verification_command(part.tool, raw_cmd) != "test_suite":
                continue
            if is_grep_piped_command(raw_cmd):
                continue
            # Never treat a command ending with `; echo ...` / `PIPESTATUS` as passing via echo's rc=0.
            low_cmd = raw_cmd.lower()
            if "pipestatus" in low_cmd or re.search(r";\s*(?:echo|printf)\b", low_cmd):
                continue
            raw_rc = (state.metadata or {}).get("returncode")
            rc = int(raw_rc) if isinstance(raw_rc, int) else None
            output = state.output or ""
            if rc is not None and rc != 0:
                continue
            if not detect_verification_passed(tool_ok=True, returncode=rc, output=output, command=raw_cmd):
                continue
            if rc is None:
                low_out = output.lower()
                if not re.search(r"\b(?:ok|passed)\b", low_out):
                    continue
            base_cmd, _ = strip_trailing_output_pipe(raw_cmd)
            if not base_cmd:
                continue
            fp = _command_fingerprint("bash", base_cmd)
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            suites.append(base_cmd)
            if len(suites) >= limit:
                suites.reverse()
                return suites
    suites.reverse()
    return suites


def _norm_changed_paths(changed_files: list[str]) -> list[str]:
    out: list[str] = []
    for cf in changed_files or []:
        norm = str(cf or "").replace("\\", "/").strip().lower().lstrip("./")
        if norm:
            out.append(norm)
    return out


def _traceback_touches_changed_files(output: str, changed_files: list[str]) -> bool:
    """Return True if any traceback `File "..."` frame references a changed file."""
    norm_changed = _norm_changed_paths(changed_files)
    if not norm_changed or not output:
        return False
    for match in re.finditer(r'File\s+"([^"]+)"', output):
        tb_path = match.group(1).replace("\\", "/").strip().lower()
        for cf in norm_changed:
            if tb_path == cf or tb_path.endswith("/" + cf):
                return True
    return False


def _module_touches_changed_files(module_name: str, changed_files: list[str]) -> bool:
    """Conservative check whether a missing module name could belong to changed files."""
    mod = (module_name or "").strip().strip("'\"").lower()
    if not mod:
        return True
    norm_changed = _norm_changed_paths(changed_files)
    if not norm_changed:
        return False
    mod_parts = [p for p in mod.split(".") if p]
    for cf in norm_changed:
        cf_stem = cf[:-3] if cf.endswith(".py") else cf
        cf_dotted = cf_stem.replace("/", ".")
        cf_parts = [p for p in cf_dotted.split(".") if p]
        if not cf_parts:
            continue
        if mod == cf_dotted or cf_dotted.startswith(mod + ".") or mod.startswith(cf_dotted + "."):
            return True
        if mod in cf_parts:
            return True
        if mod_parts and mod_parts[0] == cf_parts[0]:
            return True
    return False


def classify_env_or_invalid_failure(
    *,
    command: str,
    output: str,
    returncode: int | None,
    kind: str,
    changed_files: list[str],
    is_core_repro: bool = False,
) -> tuple[bool, str | None]:
    """Evidence-backed detection of environment/invalid-command failures unrelated to the patch.

    Hard guard: NEVER ignore any failure whose traceback touches `changed_files` or any
    `ModuleNotFoundError` whose module matches `changed_files`.
    """
    _ = command
    text = output or ""
    low = text.lower()

    # Hard guard: any traceback entering a modified file is patch-relevant.
    if _traceback_touches_changed_files(text, changed_files):
        return False, None

    mod_match = re.search(r"no module named ['\"]([^'\"]+)['\"]", text, flags=re.IGNORECASE)
    extracted_mod = mod_match.group(1).strip() if mod_match else ""
    if not extracted_mod:
        imp_match = re.search(r"failed to import test module:\s*([A-Za-z0-9_.\-]+)", text, flags=re.IGNORECASE)
        if imp_match:
            extracted_mod = imp_match.group(1).strip()

    # Case 1: invalid test target (non-existent unittest module or pytest path)
    if "unittest.loader._failedtest" in low and (
        "modulenotfounderror" in low or "attributeerror" in low or "failed to import test module" in low
    ):
        if extracted_mod and not _module_touches_changed_files(extracted_mod, changed_files):
            return True, f"invalid_test_target:{extracted_mod}"
    if kind == "test_suite" and (
        "file or directory not found" in low
        or ("collected 0 items" in low and "error" in low)
        or ("no tests ran" in low and "error" in low)
    ):
        return True, "invalid_test_target:pytest_not_found"

    # Case 2: missing unrelated dependency (module does not match changed_files)
    if mod_match and extracted_mod and not _module_touches_changed_files(extracted_mod, changed_files):
        return True, f"missing_unrelated_dependency:{extracted_mod}"

    # Also allow recognizing inline syntax/indentation error on `python -c` when output was truncated
    is_inline_python_c = bool(re.search(r"\bpython(?:3(?:\.\d+)?)?\b[^\n]*\s-c\b", (command or "").lower()))
    is_syntax_err = "syntaxerror" in low or "indentationerror" in low
    is_inline_syntax = is_syntax_err and ('file "<string>"' in low or (is_inline_python_c and 'file "' not in low))

    # Case 3: exploratory inline probe harness errors (never applied to core repros or test suites)
    if not is_core_repro and kind != "test_suite":
        if "improperlyconfigured" in low and (
            "settings are not configured" in low or "requested setting" in low
        ):
            return True, "exploratory_harness_error:improperly_configured"
        if is_inline_syntax:
            return True, "exploratory_harness_error:inline_syntax_error"
        if "doom_loop is denied" in low and returncode is None:
            return True, "exploratory_harness_error:doom_loop_denied"
        if "nameresolutionerror" in low or "temporary failure in name resolution" in low:
            return True, "exploratory_harness_error:network_unavailable"

    # Case 4: core repro itself hit an inline syntax/indentation error (maps to UNCERTAIN, never ACCEPT)
    if is_core_repro and is_inline_syntax:
        return True, "core_repro_syntax_error"

    return False, None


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
) -> tuple[RepairDecisionKind, str, dict[str, Any]]:
    """Deterministically re-run core repros + regressions and return a 3-state decision.

    Decisions:
    - `ACCEPT`: target defect repro passed, necessary regressions passed, zero non-env failures.
    - `REJECT`: target defect still fails or a clear non-env regression/failure occurred.
    - `UNCERTAIN`: insufficient evidence or core repro hit env/invalid-command error; caller
      conservatively retains the pre-repair candidate patch.
    """
    latest = tracker.latest_version
    if latest is None or latest.version <= pre_version.version:
        details: dict[str, Any] = {
            "decision": "UNCERTAIN",
            "reason": "no_edit_made",
            "pre_version": pre_version.version,
            "post_version": latest.version if latest else None,
            "pre_patch_id": pre_version.patch_id,
            "post_patch_id": latest.patch_id if latest else None,
            "classified_results": [],
            "key_evidence": ["No new candidate edit was produced during repair."],
        }
        return "UNCERTAIN", "no_edit_made", details
    if not latest.diff_text.strip():
        details = {
            "decision": "REJECT",
            "reason": "empty_diff_after_repair",
            "pre_version": pre_version.version,
            "post_version": latest.version,
            "pre_patch_id": pre_version.patch_id,
            "post_patch_id": latest.patch_id,
            "classified_results": [],
            "key_evidence": ["Repair produced an empty diff."],
        }
        return "REJECT", "empty_diff_after_repair", details
    if latest.patch_id == pre_version.patch_id:
        details = {
            "decision": "UNCERTAIN",
            "reason": "unchanged_patch_after_repair",
            "pre_version": pre_version.version,
            "post_version": latest.version,
            "pre_patch_id": pre_version.patch_id,
            "post_patch_id": latest.patch_id,
            "classified_results": [],
            "key_evidence": [f"Repair patch_id remained identical to pre-repair ({pre_version.patch_id})."],
        }
        return "UNCERTAIN", "unchanged_patch_after_repair", details

    changed_files = list(latest.changed_files)
    deterministic_runs: list[dict[str, Any]] = []
    classified_results: list[dict[str, Any]] = []
    key_evidence: list[str] = []
    evaluated_base_fps: set[str] = set()
    executed_raw_fps: set[str] = set()

    def _find_reusable_raw_run(exec_cmd: str):
        exec_fp = _command_fingerprint("bash", exec_cmd)
        for t in reversed(latest.tests_run):
            if t.tool not in {"bash", "run_shell"}:
                continue
            if is_grep_piped_command(t.command):
                continue
            if t.command_fingerprint == exec_fp:
                return t
        return None

    def _record_classified(
        *,
        category: VerificationCategory,
        label: str,
        original_cmd: str,
        executed_cmd: str,
        stripped_pipe: str | None,
        kind: str,
        passed: bool,
        returncode: int | None,
        reused: bool,
        is_core_repro: bool,
        env_reason: str | None,
        output_excerpt: str,
    ) -> None:
        item = {
            "category": category,
            "label": label,
            "command": original_cmd,
            "executed_command": executed_cmd,
            "stripped_pipe": stripped_pipe,
            "kind": kind,
            "passed": passed,
            "returncode": returncode,
            "reused": reused,
            "is_core_repro": is_core_repro,
            "env_reason": env_reason,
            "output_excerpt": (output_excerpt or "")[:400],
        }
        classified_results.append(item)
        if not passed:
            reason_tag = f" ({env_reason})" if env_reason else ""
            key_evidence.append(f"[{category}{reason_tag}] FAIL rc={returncode}: {executed_cmd}")
        elif stripped_pipe:
            key_evidence.append(f"[{category}] PASS (stripped |{stripped_pipe}) rc={returncode}: {executed_cmd}")
        else:
            key_evidence.append(f"[{category}] PASS rc={returncode}: {executed_cmd}")

    def _run_bash_check(
        raw_cmd: str,
        label: str,
        *,
        default_category: VerificationCategory,
        is_core_repro: bool = False,
    ) -> tuple[VerificationCategory, bool]:
        exec_cmd, stripped_pipe = strip_trailing_output_pipe(raw_cmd)
        if not exec_cmd:
            exec_cmd = raw_cmd.strip()
        exec_fp = _command_fingerprint("bash", exec_cmd)
        evaluated_base_fps.add(exec_fp)

        reusable = _find_reusable_raw_run(exec_cmd)
        if reusable is not None:
            passed = detect_verification_passed(
                tool_ok=reusable.passed,
                returncode=reusable.returncode,
                output=reusable.output_excerpt,
                command=reusable.command,
            )
            rc = reusable.returncode
            out_text = reusable.output_excerpt
            kind = reusable.kind
            reused = True
        else:
            was_locked = tools.tools_locked
            tools.tools_locked = False
            try:
                ctx = tools.make_context(session_id, [])
                res = tools.execute("bash", {"command": exec_cmd}, ctx)
            finally:
                tools.tools_locked = was_locked
            raw_rc = res.metadata.get("returncode") if res.metadata else None
            rc = int(raw_rc) if isinstance(raw_rc, int) else (0 if res.ok else 1)
            test_rec, _ = tracker.record_verification_execution(
                step=step,
                tool="bash",
                command=exec_cmd,
                tool_ok=res.ok,
                returncode=rc,
                output=res.content,
            )
            passed = test_rec.passed
            out_text = res.content
            kind = test_rec.kind
            reused = False

        executed_raw_fps.add(exec_fp)
        category: VerificationCategory = default_category
        env_reason: str | None = None
        if not passed:
            is_env, env_reason = classify_env_or_invalid_failure(
                command=exec_cmd,
                output=out_text,
                returncode=rc,
                kind=kind,
                changed_files=changed_files,
                is_core_repro=is_core_repro,
            )
            if is_env:
                category = "env_or_invalid_command"

        deterministic_runs.append(
            {
                "label": label,
                "command": raw_cmd,
                "executed_command": exec_cmd,
                "stripped_pipe": stripped_pipe,
                "reused": reused,
                "passed": passed,
                "returncode": rc,
                "category": category,
                "env_reason": env_reason,
            }
        )
        _record_classified(
            category=category,
            label=label,
            original_cmd=raw_cmd,
            executed_cmd=exec_cmd,
            stripped_pipe=stripped_pipe,
            kind=kind,
            passed=passed,
            returncode=rc,
            reused=reused,
            is_core_repro=is_core_repro,
            env_reason=env_reason,
            output_excerpt=out_text,
        )
        return category, passed

    # 1. Core defect repros: unresolved historical failure evidence + Verifier failed_test
    core_seen_fps: set[str] = set()
    for ev in list(tracker.unresolved_failures()):
        if ev.evidence_id not in pre_unresolved_ids or ev.tool not in {"bash", "run_shell"} or not ev.command.strip():
            continue
        exec_cmd, _ = strip_trailing_output_pipe(ev.command)
        base_fp = _command_fingerprint("bash", exec_cmd or ev.command)
        if base_fp in core_seen_fps:
            continue
        core_seen_fps.add(base_fp)
        _run_bash_check(
            ev.command,
            f"historical_failure:{ev.evidence_id}",
            default_category="core_defect_repro",
            is_core_repro=True,
        )

    verifier_cmd = _resolve_runnable_failed_test(verdict.failed_test, tracker)
    verifier_cmd_passed: bool | None = None
    if verifier_cmd is not None:
        v_exec, _ = strip_trailing_output_pipe(verifier_cmd)
        v_fp = _command_fingerprint("bash", v_exec or verifier_cmd)
        if v_fp not in core_seen_fps:
            core_seen_fps.add(v_fp)
            _, verifier_cmd_passed = _run_bash_check(
                verifier_cmd,
                "verifier_failed_test",
                default_category="core_defect_repro",
                is_core_repro=True,
            )
        else:
            matched = next(
                (r for r in classified_results if _command_fingerprint("bash", r["executed_command"]) == v_fp),
                None,
            )
            verifier_cmd_passed = bool(matched["passed"]) if matched is not None else None

    # 2. Regression suites: Builder's prior genuinely passing suites + Independent Verifier's passing suites
    prior_passing_suites: list[tuple[str, str]] = []
    seen_suite_fps: set[str] = set(core_seen_fps)
    builder_suite_count = 0
    for t in reversed(tracker.all_tests):
        if t.candidate_version > pre_version.version or t.kind != "test_suite" or t.tool not in {"bash", "run_shell"}:
            continue
        if is_grep_piped_command(t.command):
            continue
        genuinely_passed = detect_verification_passed(
            tool_ok=t.passed,
            returncode=t.returncode,
            output=t.output_excerpt,
            command=t.command,
        )
        if not genuinely_passed:
            continue
        base_cmd, _ = strip_trailing_output_pipe(t.command)
        if not base_cmd:
            continue
        base_fp = _command_fingerprint("bash", base_cmd)
        if base_fp in seen_suite_fps:
            continue
        seen_suite_fps.add(base_fp)
        prior_passing_suites.append((t.command, "regression_suite:builder"))
        builder_suite_count += 1
        if builder_suite_count >= 3:
            break

    verifier_suite_count = 0
    for suite_cmd in verdict.observed_passing_suites or []:
        base_cmd, _ = strip_trailing_output_pipe(suite_cmd)
        if not base_cmd:
            continue
        base_fp = _command_fingerprint("bash", base_cmd)
        if base_fp in seen_suite_fps:
            continue
        seen_suite_fps.add(base_fp)
        prior_passing_suites.append((suite_cmd, "regression_suite:verifier"))
        verifier_suite_count += 1
        if verifier_suite_count >= 3:
            break

    for suite_cmd, suite_label in prior_passing_suites:
        _run_bash_check(
            suite_cmd,
            suite_label,
            default_category="regression_suite",
            is_core_repro=False,
        )

    # 3. Classify remaining post-repair test executions recorded on `latest`
    for t in list(latest.tests_run):
        if t.kind not in {"test_suite", "assert_probe", "script_probe"}:
            continue
        base_cmd, stripped_pipe = strip_trailing_output_pipe(t.command)
        base_fp = _command_fingerprint("bash", base_cmd or t.command)
        if base_fp in executed_raw_fps:
            # Already evaluated cleanly as a raw runner command (supersedes any piped duplicate).
            continue
        if is_grep_piped_command(t.command):
            # Never trust exit codes inverted/masked by grep-family pipes as pass or fail evidence.
            _record_classified(
                category="env_or_invalid_command",
                label="post_repair_piped_skipped",
                original_cmd=t.command,
                executed_cmd=base_cmd or t.command,
                stripped_pipe=stripped_pipe,
                kind=t.kind,
                passed=False,
                returncode=t.returncode,
                reused=True,
                is_core_repro=False,
                env_reason="masked_grep_pipe",
                output_excerpt=t.output_excerpt,
            )
            continue
        passed = detect_verification_passed(
            tool_ok=t.passed,
            returncode=t.returncode,
            output=t.output_excerpt,
            command=t.command,
        )
        default_cat: VerificationCategory = "regression_suite" if t.kind == "test_suite" else "exploratory_probe"
        category = default_cat
        env_reason = None
        if not passed:
            is_env, env_reason = classify_env_or_invalid_failure(
                command=t.command,
                output=t.output_excerpt,
                returncode=t.returncode,
                kind=t.kind,
                changed_files=changed_files,
                is_core_repro=False,
            )
            if is_env:
                category = "env_or_invalid_command"
        _record_classified(
            category=category,
            label=f"post_repair_step:{t.step}",
            original_cmd=t.command,
            executed_cmd=base_cmd or t.command,
            stripped_pipe=stripped_pipe,
            kind=t.kind,
            passed=passed,
            returncode=t.returncode,
            reused=True,
            is_core_repro=False,
            env_reason=env_reason,
            output_excerpt=t.output_excerpt,
        )

    remaining_pre_unresolved = [
        ev.evidence_id for ev in tracker.unresolved_failures() if ev.evidence_id in pre_unresolved_ids
    ]

    core_entries = [r for r in classified_results if r["category"] == "core_defect_repro"]
    reg_entries = [r for r in classified_results if r["category"] == "regression_suite"]
    probe_entries = [r for r in classified_results if r["category"] == "exploratory_probe"]
    env_entries = [r for r in classified_results if r["category"] == "env_or_invalid_command"]

    core_failed = [r for r in core_entries if not r["passed"]]
    reg_failed = [r for r in reg_entries if not r["passed"]]
    probe_failed = [r for r in probe_entries if not r["passed"]]
    core_env_failed = [r for r in env_entries if r.get("is_core_repro")]
    passing_all = [r for r in (core_entries + reg_entries + probe_entries) if r["passed"]]
    passing_strong = [r for r in (core_entries + reg_entries) if r["passed"]] + [
        r for r in probe_entries if r["passed"] and r.get("kind") == "assert_probe"
    ]

    if core_failed:
        decision: RepairDecisionKind = "REJECT"
        reason = "core_defect_repro_failed"
    elif reg_failed:
        decision = "REJECT"
        reason = "regression_suite_failed"
    elif probe_failed:
        decision = "REJECT"
        reason = "exploratory_probe_failed"
    elif core_env_failed:
        decision = "UNCERTAIN"
        reason = "core_defect_repro_env_or_invalid"
    elif remaining_pre_unresolved:
        decision = "UNCERTAIN"
        reason = "unresolved_historical_failures_remain"
    elif not passing_all:
        decision = "UNCERTAIN"
        reason = "no_passing_verification_on_repair"
    elif not core_entries and not passing_strong:
        decision = "UNCERTAIN"
        reason = "insufficient_verification_evidence"
    else:
        decision = "ACCEPT"
        reason = "verification_improved"

    post_tests = list(latest.tests_run)
    post_failures = [t for t in post_tests if not t.passed and t.kind in {"test_suite", "assert_probe", "script_probe"}]
    post_passes = [t for t in post_tests if t.passed and t.kind in {"test_suite", "assert_probe", "script_probe"}]

    details = {
        "decision": decision,
        "reason": reason,
        "pre_version": pre_version.version,
        "post_version": latest.version,
        "pre_patch_id": pre_version.patch_id,
        "post_patch_id": latest.patch_id,
        "classified_results": classified_results,
        "key_evidence": key_evidence,
        "deterministic_runs": deterministic_runs,
        "remaining_pre_unresolved": remaining_pre_unresolved,
        "verifier_cmd_passed": verifier_cmd_passed,
        "post_test_pass_count": len(post_passes),
        "post_test_fail_count": len(post_failures),
    }
    return decision, reason, details


__all__ = [
    "IndependentVerifier",
    "RepairDecisionKind",
    "VerificationCategory",
    "VerifierRunSummary",
    "VerifierTriggerEvaluator",
    "VerifierVerdict",
    "build_repair_feedback_prompt",
    "build_self_reflect_prompt",
    "build_verifier_prompt",
    "classify_env_or_invalid_failure",
    "evaluate_repair_improvement",
    "parse_verifier_verdict",
]
