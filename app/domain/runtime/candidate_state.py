from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from app.domain.runtime.budget import TokenBudget
from app.message_v2 import utc_now_iso

MUTATING_TOOLS = frozenset({"edit", "multiedit", "write_file", "apply_patch", "revert_patch"})
VERIFICATION_TOOLS = frozenset({"bash", "run_shell", "run_unittest"})

_TEST_RUNNER_TOKENS = ("pytest", "runtests.py", "runtests", "unittest", "tox")
_OUTPUT_FILTER_COMMANDS = frozenset({"grep", "egrep", "fgrep", "rg", "head", "tail", "sed", "awk", "tee"})
_GREP_FAMILY_FILTERS = frozenset({"grep", "egrep", "fgrep", "rg"})
_FAILURE_PATTERNS = (
    re.compile(r"failed \("),
    re.compile(r"(?:^|\n)\s*(?:fail|error):\s+\S+"),
    re.compile(r"(?:^|\n)failed\s+\S+"),
    re.compile(r"(?<!expected\s)\bfailures=[1-9]\d*"),
    re.compile(r"\berrors=[1-9]\d*"),
    re.compile(r"\b[1-9]\d*\s+failed\b"),
    re.compile(r"assertionerror:"),
    re.compile(r"assertionerror\n"),
    re.compile(r"traceback \(most recent call last\)"),
)


def _find_last_top_level_pipe(command: str) -> int:
    """Return index of the last unquoted single '|' (not '||'), or -1."""
    in_single = False
    in_double = False
    escaped = False
    last_pipe = -1
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                i += 2
                continue
            if i > 0 and command[i - 1] == "|":
                i += 1
                continue
            last_pipe = i
        i += 1
    return last_pipe


def _has_unquoted_shell_chain(segment: str) -> bool:
    """Return True if segment contains unquoted ';', '&', or '|'."""
    in_single = False
    in_double = False
    escaped = False
    for ch in segment:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and ch in {";", "&", "|"}:
            return True
    return False


def strip_trailing_output_pipe(command: str) -> tuple[str, str | None]:
    """Strip trailing output-filtering shell pipe(s) so raw test exit codes are preserved.

    Preserves pipes inside quotes (e.g. `grep -E "^(FAIL|ERROR):"`) and refuses to strip
    when the right-hand side is chained with `;`, `&`, or another command.
    Returns `(stripped_command, filter_name)` where `filter_name` is `None` if nothing stripped.
    """
    current = (command or "").strip()
    if not current:
        return "", None
    stripped_filters: list[str] = []
    while True:
        pipe_idx = _find_last_top_level_pipe(current)
        if pipe_idx <= 0:
            break
        lhs = current[:pipe_idx]
        rhs = current[pipe_idx + 1 :].strip()
        if not lhs.strip() or not rhs or _has_unquoted_shell_chain(rhs):
            break
        token_match = re.match(r"^([A-Za-z0-9_.-]+)(?:\s|$)", rhs)
        if not token_match:
            break
        filter_cmd = token_match.group(1).lower()
        if filter_cmd not in _OUTPUT_FILTER_COMMANDS:
            break
        lhs_clean = re.sub(r"\s+2>&1\s*$", "", lhs.rstrip()).strip()
        if not lhs_clean:
            break
        stripped_filters.append(filter_cmd)
        current = lhs_clean
    if not stripped_filters:
        return (command or "").strip(), None
    stripped_filters.reverse()
    return current, "|".join(stripped_filters)


def is_grep_piped_command(command: str) -> bool:
    """Return True if the command pipes output through grep/egrep/fgrep/rg."""
    _, filter_name = strip_trailing_output_pipe(command)
    if not filter_name:
        return False
    return any(tok in _GREP_FAMILY_FILTERS for tok in filter_name.split("|"))


def _sha256_bytes(data: bytes | None) -> str | None:
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def _canonicalize_command(command: str) -> str:
    """Normalize whitespace while preserving semantic tokens/arguments verbatim.

    Changing e.g. `MsgOrigin('a.rst', 0)` to `o` produces a different canonical
    fingerprint so a weakened self-test can never masquerade as the original test.
    """
    return " ".join((command or "").strip().split())


def _command_fingerprint(tool: str, command: str) -> str:
    canonical = f"{tool.strip().lower()}::{_canonicalize_command(command)}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def classify_verification_command(tool: str, command: str) -> Literal["test_suite", "assert_probe", "script_probe", "other"]:
    t = tool.strip().lower()
    if t == "run_unittest":
        return "test_suite"
    lowered = (command or "").lower()
    if any(tok in lowered for tok in _TEST_RUNNER_TOKENS):
        return "test_suite"
    if re.search(r"\bpython(?:3(?:\.\d+)?)?(?:\.exe)?[\"']?[^\n]*\s-c\b", lowered) and "assert" in lowered:
        return "assert_probe"
    if re.search(r"\bpython(?:3(?:\.\d+)?)?(?:\.exe)?\b", lowered) and ("py_compile" not in lowered):
        return "script_probe"
    return "other"


def extract_failure_summary(output: str, *, max_chars: int = 1200) -> str:
    """Extract concise assertion/error evidence from tool output."""
    text = (output or "").strip()
    if not text:
        return "<empty output>"
    lines = text.splitlines()
    picked: list[str] = []
    for line in lines:
        low = line.lower()
        if any(
            marker in low
            for marker in (
                "assertionerror",
                "error:",
                "fail:",
                "failed",
                "failures=",
                "errors=",
                "ok (",
                "traceback",
                'file "',
                "typeerror",
                "attributeerror",
                "valueerror",
                "keyerror",
                "indexerror",
                "importerror",
                "modulenotfounderror",
                "syntaxerror",
                "indentationerror",
                "improperlyconfigured",
                "nameresolutionerror",
                "returncode:",
            )
        ):
            picked.append(line.rstrip())
    if not picked:
        picked = lines[-12:]
    summary = "\n".join(picked[-20:]).strip()
    if len(summary) > max_chars:
        return summary[-max_chars:]
    return summary


def detect_verification_passed(
    *,
    tool_ok: bool,
    returncode: int | None,
    output: str,
    command: str = "",
) -> bool:
    _ = command
    if not tool_ok:
        return False
    if returncode is not None and returncode != 0:
        return False
    lowered = (output or "").lower()
    if any(pattern.search(lowered) for pattern in _FAILURE_PATTERNS):
        return False
    return True


@dataclass
class TestExecutionRecord:
    step: int
    candidate_version: int
    tool: str
    command: str
    command_fingerprint: str
    kind: Literal["test_suite", "assert_probe", "script_probe", "other"]
    passed: bool
    returncode: int | None
    output_excerpt: str
    executed_at: str = field(default_factory=utc_now_iso)


@dataclass
class FailureEvidenceRecord:
    evidence_id: str
    step: int
    candidate_version: int
    tool: str
    command: str
    command_fingerprint: str
    kind: Literal["test_suite", "assert_probe", "script_probe"]
    failure_summary: str
    returncode: int | None
    status: Literal["unresolved", "reverified_passed", "dismissed_by_verifier"] = "unresolved"
    reverified_on_version: int | None = None
    reverified_step: int | None = None
    verifier_note: str | None = None
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class CandidatePatchVersion:
    version: int
    patch_id: str
    step: int
    tool_name: str
    changed_files: list[str]
    diff_text: str
    diff_sha256: str
    file_sha256s: dict[str, str | None]
    cumulative_tokens: int
    remaining_tokens: int | None
    remaining_steps: int | None
    cumulative_cost_usd: float
    tests_run: list[TestExecutionRecord] = field(default_factory=list)
    unresolved_failure_ids: list[str] = field(default_factory=list)
    verifier_trigger_reason: str | None = None
    verifier_verdict: Literal["PASS", "FAIL", "UNCERTAIN"] | None = None
    verifier_report: dict[str, Any] | None = None
    rolled_back_from_version: int | None = None
    created_at: str = field(default_factory=utc_now_iso)


@dataclass
class RollbackResult:
    ok: bool
    target_version: int
    target_patch_id: str
    restored_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    new_version: int | None = None
    error: str | None = None


class CandidatePatchTracker:
    """Versioned candidate patch snapshots, Failure Evidence Preservation, and lossless rollback.

    Design invariants:
    1. Pure-Python host-side unified diffs against pre-session file byte baselines (no `git` required).
    2. Anti-Test-Weakening: a passing verification command NEVER clears a prior FailureEvidenceRecord
       unless the exact same canonical failing command re-passes on a newer candidate version, OR an
       independent Verifier explicitly dismisses that evidence with a written rationale.
    3. Lossless byte-exact rollback restores every file touched since a target candidate version
       (and removes files newly created after that version), verified by SHA-256 checksums.
    """

    def __init__(
        self,
        workspace: Path,
        session_root: Path,
        session_id: str,
    ) -> None:
        self.workspace = workspace.resolve()
        self.session_root = session_root.resolve()
        self.session_id = session_id
        safe_id = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in (session_id or "default"))
        self.store_dir = self.session_root / "candidates" / safe_id
        self.state_path = self.store_dir / "state.json"
        self._lock = threading.RLock()

        self._baseline_files: dict[str, bytes | None] = {}
        self._version_snapshots: dict[int, dict[str, bytes | None]] = {}
        self.versions: list[CandidatePatchVersion] = []
        self.failure_evidences: list[FailureEvidenceRecord] = []
        self.all_tests: list[TestExecutionRecord] = []

        self.consecutive_edit_steps_without_validation: int = 0
        self.consecutive_bash_turns_since_last_edit: int = 0
        self._active_version: int = 0

    @property
    def active_version(self) -> int:
        with self._lock:
            return self._active_version

    @property
    def latest_version(self) -> CandidatePatchVersion | None:
        with self._lock:
            return self.versions[-1] if self.versions else None

    def get_version(self, version: int) -> CandidatePatchVersion | None:
        with self._lock:
            for item in self.versions:
                if item.version == version:
                    return item
            return None

    def get_by_patch_id(self, patch_id: str) -> CandidatePatchVersion | None:
        with self._lock:
            for item in reversed(self.versions):
                if item.patch_id == patch_id:
                    return item
            return None

    def unresolved_failures(self) -> list[FailureEvidenceRecord]:
        with self._lock:
            return [ev for ev in self.failure_evidences if ev.status == "unresolved"]

    def has_unresolved_failures(self) -> bool:
        return bool(self.unresolved_failures())

    def _to_rel_posix(self, path_like: str | Path) -> str | None:
        raw = str(path_like or "").strip()
        if not raw:
            return None
        p = Path(raw)
        resolved = p.resolve() if p.is_absolute() else (self.workspace / p).resolve()
        try:
            rel = resolved.relative_to(self.workspace)
        except ValueError:
            return None
        return rel.as_posix()

    def capture_baseline_before_edit(self, path_like: str | Path) -> str | None:
        """Snapshot pre-session raw bytes of a file before its first mutation."""
        rel = self._to_rel_posix(path_like)
        if rel is None:
            return None
        with self._lock:
            if rel not in self._baseline_files:
                abs_path = (self.workspace / rel).resolve()
                self._baseline_files[rel] = abs_path.read_bytes() if abs_path.is_file() else None
            return rel

    def _compute_unified_diff(self, current_bytes: dict[str, bytes | None]) -> tuple[list[str], str]:
        changed_files: list[str] = []
        diff_chunks: list[str] = []
        for rel in sorted(set(self._baseline_files) | set(current_bytes)):
            before_raw = self._baseline_files.get(rel)
            after_raw = current_bytes.get(rel)
            if before_raw == after_raw:
                continue
            changed_files.append(rel)
            before_text = (before_raw or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            after_text = (after_raw or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            from_label = "/dev/null" if before_raw is None else f"a/{rel}"
            to_label = "/dev/null" if after_raw is None else f"b/{rel}"
            raw_lines = list(difflib.unified_diff(before_text, after_text, fromfile=from_label, tofile=to_label))
            if raw_lines:
                normalized_lines: list[str] = []
                for line in raw_lines:
                    if line.endswith("\n"):
                        normalized_lines.append(line)
                    else:
                        normalized_lines.append(line + "\n")
                        if not line.startswith(("--- ", "+++ ", "@@ ")):
                            normalized_lines.append("\\ No newline at end of file\n")
                header = f"diff --git a/{rel} b/{rel}\n"
                if before_raw is None:
                    header += "new file mode 100644\n"
                elif after_raw is None:
                    header += "deleted file mode 100644\n"
                diff_chunks.append(header + "".join(normalized_lines))
        return changed_files, "".join(diff_chunks)

    def record_candidate_version(
        self,
        *,
        step: int,
        tool_name: str,
        touched_paths: list[str | Path] | None = None,
        token_budget: TokenBudget | None = None,
        remaining_steps_override: int | None = None,
        rolled_back_from_version: int | None = None,
    ) -> CandidatePatchVersion:
        """Record a new candidate patch version snapshot after a successful edit/revert."""
        with self._lock:
            for item in touched_paths or []:
                self.capture_baseline_before_edit(item)

            current_bytes: dict[str, bytes | None] = {}
            for rel in sorted(self._baseline_files):
                abs_path = (self.workspace / rel).resolve()
                current_bytes[rel] = abs_path.read_bytes() if abs_path.is_file() else None

            changed_files, diff_text = self._compute_unified_diff(current_bytes)
            diff_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
            patch_id = "empty" if not diff_text.strip() else diff_sha256[:12]
            file_sha256s = {rel: _sha256_bytes(data) for rel, data in current_bytes.items()}

            if token_budget is not None:
                snap = token_budget.snapshot()
                cum_tokens = int(snap["total_tokens"])
                rem_tokens = snap["remaining_tokens"]
                rem_steps = remaining_steps_override if remaining_steps_override is not None else snap["remaining_steps"]
                cum_cost = float(snap["estimated_cost_usd"])
            else:
                cum_tokens = 0
                rem_tokens = None
                rem_steps = remaining_steps_override
                cum_cost = 0.0

            version_num = len(self.versions) + 1
            self._version_snapshots[version_num] = dict(current_bytes)
            record = CandidatePatchVersion(
                version=version_num,
                patch_id=patch_id,
                step=step,
                tool_name=tool_name,
                changed_files=changed_files,
                diff_text=diff_text,
                diff_sha256=diff_sha256,
                file_sha256s=file_sha256s,
                cumulative_tokens=cum_tokens,
                remaining_tokens=rem_tokens,
                remaining_steps=rem_steps,
                cumulative_cost_usd=cum_cost,
                unresolved_failure_ids=[ev.evidence_id for ev in self.failure_evidences if ev.status == "unresolved"],
                rolled_back_from_version=rolled_back_from_version,
            )
            self.versions.append(record)
            self._active_version = version_num
            if tool_name in {"edit", "multiedit", "write_file", "apply_patch"}:
                self.consecutive_edit_steps_without_validation += 1
                self.consecutive_bash_turns_since_last_edit = 0
            elif tool_name in {"revert_patch", "rollback"}:
                self.consecutive_bash_turns_since_last_edit = 0
            self._persist_locked(record, current_bytes)
            return record

    def record_verification_execution(
        self,
        *,
        step: int,
        tool: str,
        command: str,
        tool_ok: bool,
        returncode: int | None,
        output: str,
    ) -> tuple[TestExecutionRecord, FailureEvidenceRecord | None]:
        """Record a test/verification command and enforce Failure Evidence Preservation.

        - Preserves any failed test_suite / assert_probe / script_probe as an unresolved
          FailureEvidenceRecord.
        - A different passing command NEVER resolves an earlier FailureEvidenceRecord;
          only re-running the exact same canonical failing command cleanly marks it
          `reverified_passed`.
        """
        with self._lock:
            kind = classify_verification_command(tool, command)
            fp = _command_fingerprint(tool, command)
            passed = detect_verification_passed(
                tool_ok=tool_ok,
                returncode=returncode,
                output=output,
                command=command,
            )
            excerpt = extract_failure_summary(output, max_chars=800) if not passed else (output or "").strip()[-400:]

            test_rec = TestExecutionRecord(
                step=step,
                candidate_version=self._active_version,
                tool=tool,
                command=command,
                command_fingerprint=fp,
                kind=kind,
                passed=passed,
                returncode=returncode,
                output_excerpt=excerpt,
            )
            self.all_tests.append(test_rec)
            if self.versions:
                self.versions[-1].tests_run.append(test_rec)

            if kind in {"test_suite", "assert_probe", "script_probe"}:
                self.consecutive_edit_steps_without_validation = 0
            if self._active_version > 0 and tool in {"bash", "run_shell"}:
                self.consecutive_bash_turns_since_last_edit += 1

            created_or_updated: FailureEvidenceRecord | None = None
            if not passed and kind in {"test_suite", "assert_probe", "script_probe"}:
                existing = next(
                    (ev for ev in self.failure_evidences if ev.command_fingerprint == fp and ev.status == "unresolved"),
                    None,
                )
                if existing is not None:
                    existing.step = step
                    existing.candidate_version = self._active_version
                    existing.failure_summary = extract_failure_summary(output)
                    existing.returncode = returncode
                    created_or_updated = existing
                else:
                    ev = FailureEvidenceRecord(
                        evidence_id=f"fe_{len(self.failure_evidences) + 1}",
                        step=step,
                        candidate_version=self._active_version,
                        tool=tool,
                        command=command,
                        command_fingerprint=fp,
                        kind=kind,
                        failure_summary=extract_failure_summary(output),
                        returncode=returncode,
                    )
                    self.failure_evidences.append(ev)
                    created_or_updated = ev
            elif passed:
                # Resolve historical failures whose exact canonical command re-passed, OR whose
                # trailing-pipe-stripped base runner command re-passed cleanly without grep masking.
                base_cmd, _ = strip_trailing_output_pipe(command)
                base_fp = _command_fingerprint(tool, base_cmd) if base_cmd else fp
                has_grep_pipe = is_grep_piped_command(command)
                for ev in self.failure_evidences:
                    if ev.status != "unresolved":
                        continue
                    if ev.command_fingerprint == fp:
                        ev.status = "reverified_passed"
                        ev.reverified_on_version = self._active_version
                        ev.reverified_step = step
                    elif not has_grep_pipe and ev.tool == tool:
                        ev_base_cmd, _ = strip_trailing_output_pipe(ev.command)
                        ev_base_fp = _command_fingerprint(ev.tool, ev_base_cmd) if ev_base_cmd else ev.command_fingerprint
                        if ev_base_fp == base_fp:
                            ev.status = "reverified_passed"
                            ev.reverified_on_version = self._active_version
                            ev.reverified_step = step

            if self.versions:
                self.versions[-1].unresolved_failure_ids = [
                    ev.evidence_id for ev in self.failure_evidences if ev.status == "unresolved"
                ]
            self._persist_state_only_locked()
            return test_rec, created_or_updated

    def record_verifier_outcome(
        self,
        version: int,
        *,
        trigger_reason: str,
        verdict: Literal["PASS", "FAIL", "UNCERTAIN"],
        report: dict[str, Any] | None = None,
    ) -> CandidatePatchVersion | None:
        """Attach independent Verifier trigger metadata & structured verdict to a candidate version."""
        with self._lock:
            target = self.get_version(version)
            if target is None:
                return None
            target.verifier_trigger_reason = trigger_reason
            target.verifier_verdict = verdict
            target.verifier_report = dict(report) if report is not None else None
            self._persist_state_only_locked()
            return target

    def dismiss_failure_evidence(self, evidence_id: str, *, verifier_note: str) -> bool:
        """Allow the independent Verifier to explicitly dismiss an invalid historical failure test."""
        with self._lock:
            for ev in self.failure_evidences:
                if ev.evidence_id == evidence_id and ev.status == "unresolved":
                    ev.status = "dismissed_by_verifier"
                    ev.verifier_note = verifier_note.strip() or "Dismissed by independent Verifier."
                    if self.versions:
                        self.versions[-1].unresolved_failure_ids = [
                            item.evidence_id for item in self.failure_evidences if item.status == "unresolved"
                        ]
                    self._persist_state_only_locked()
                    return True
            return False

    def rollback_to_version(
        self,
        version: int,
        *,
        step: int = 0,
        token_budget: TokenBudget | None = None,
    ) -> RollbackResult:
        """Losslessly restore workspace files to the exact byte state of `version`."""
        with self._lock:
            target = self.get_version(version)
            if target is None:
                return RollbackResult(
                    ok=False,
                    target_version=version,
                    target_patch_id="",
                    error=f"Candidate patch version {version} not found.",
                )
            snapshot = self._version_snapshots.get(version)
            if snapshot is None:
                return RollbackResult(
                    ok=False,
                    target_version=version,
                    target_patch_id=target.patch_id,
                    error=f"Raw byte snapshot for version {version} is unavailable.",
                )

            restored: list[str] = []
            removed: list[str] = []
            all_rels = sorted(set(self._baseline_files) | set(snapshot))
            for rel in all_rels:
                abs_path = (self.workspace / rel).resolve()
                desired = snapshot.get(rel)
                if desired is None:
                    # File did not exist at target version (e.g. created during failed repair)
                    if rel in self._baseline_files and self._baseline_files[rel] is not None and rel not in snapshot:
                        # File existed before session and was untouched before target version -> restore baseline
                        abs_path.parent.mkdir(parents=True, exist_ok=True)
                        abs_path.write_bytes(self._baseline_files[rel] or b"")
                        restored.append(rel)
                    elif abs_path.exists():
                        abs_path.unlink()
                        removed.append(rel)
                else:
                    abs_path.parent.mkdir(parents=True, exist_ok=True)
                    abs_path.write_bytes(desired)
                    actual_sha = _sha256_bytes(abs_path.read_bytes())
                    expected_sha = target.file_sha256s.get(rel)
                    if expected_sha is not None and actual_sha != expected_sha:
                        return RollbackResult(
                            ok=False,
                            target_version=version,
                            target_patch_id=target.patch_id,
                            restored_files=restored,
                            removed_files=removed,
                            error=f"SHA-256 verification failed after restoring {rel}.",
                        )
                    restored.append(rel)

            from_ver = self._active_version
            new_rec = self.record_candidate_version(
                step=step,
                tool_name="rollback",
                token_budget=token_budget,
                rolled_back_from_version=from_ver,
            )
            return RollbackResult(
                ok=True,
                target_version=version,
                target_patch_id=target.patch_id,
                restored_files=restored,
                removed_files=removed,
                new_version=new_rec.version,
            )

    def rollback_to_patch_id(
        self,
        patch_id: str,
        *,
        step: int = 0,
        token_budget: TokenBudget | None = None,
    ) -> RollbackResult:
        target = self.get_by_patch_id(patch_id)
        if target is None:
            return RollbackResult(
                ok=False,
                target_version=0,
                target_patch_id=patch_id,
                error=f"Candidate patch_id {patch_id} not found.",
            )
        return self.rollback_to_version(target.version, step=step, token_budget=token_budget)

    def restore_workspace_integrity(self, version: int) -> bool:
        """Verify workspace files match `version` byte-for-byte; silently restore if tampered.

        Used as a read-only integrity guard around independent Verifier runs so a Verifier
        shell command can never mutate the candidate patch without recording a spurious edit.
        Returns True if any file differed and was restored, False if already intact.
        """
        with self._lock:
            snapshot = self._version_snapshots.get(version)
            if snapshot is None:
                return False
            tampered = False
            all_rels = sorted(set(self._baseline_files) | set(snapshot))
            for rel in all_rels:
                abs_path = (self.workspace / rel).resolve()
                desired = snapshot.get(rel)
                if desired is None:
                    if rel in self._baseline_files and self._baseline_files[rel] is not None and rel not in snapshot:
                        expected = self._baseline_files[rel]
                        current = abs_path.read_bytes() if abs_path.is_file() else None
                        if current != expected:
                            abs_path.parent.mkdir(parents=True, exist_ok=True)
                            abs_path.write_bytes(expected or b"")
                            tampered = True
                    elif abs_path.exists():
                        abs_path.unlink()
                        tampered = True
                else:
                    current = abs_path.read_bytes() if abs_path.is_file() else None
                    if current != desired:
                        abs_path.parent.mkdir(parents=True, exist_ok=True)
                        abs_path.write_bytes(desired)
                        tampered = True
            return tampered

    def summary(self) -> dict[str, Any]:
        with self._lock:
            latest = self.versions[-1] if self.versions else None
            return {
                "session_id": self.session_id,
                "state_path": str(self.state_path),
                "version_count": len(self.versions),
                "active_version": self._active_version,
                "latest_patch_id": latest.patch_id if latest else None,
                "latest_changed_files": list(latest.changed_files) if latest else [],
                "total_tests_run": len(self.all_tests),
                "total_failure_evidences": len(self.failure_evidences),
                "unresolved_failure_count": sum(1 for ev in self.failure_evidences if ev.status == "unresolved"),
                "reverified_failure_count": sum(1 for ev in self.failure_evidences if ev.status == "reverified_passed"),
                "dismissed_failure_count": sum(1 for ev in self.failure_evidences if ev.status == "dismissed_by_verifier"),
                "consecutive_edit_steps_without_validation": self.consecutive_edit_steps_without_validation,
                "consecutive_bash_turns_since_last_edit": self.consecutive_bash_turns_since_last_edit,
            }

    def _persist_locked(self, record: CandidatePatchVersion, current_bytes: dict[str, bytes | None]) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        diff_path = self.store_dir / f"v{record.version}_{record.patch_id}.diff"
        diff_path.write_text(record.diff_text, encoding="utf-8", newline="\n")
        self._persist_state_only_locked()

    def _persist_state_only_locked(self) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": self.session_id,
            "workspace": str(self.workspace),
            "active_version": self._active_version,
            "consecutive_edit_steps_without_validation": self.consecutive_edit_steps_without_validation,
            "consecutive_bash_turns_since_last_edit": self.consecutive_bash_turns_since_last_edit,
            "versions": [asdict(v) for v in self.versions],
            "failure_evidences": [asdict(ev) for ev in self.failure_evidences],
        }
        self.state_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
