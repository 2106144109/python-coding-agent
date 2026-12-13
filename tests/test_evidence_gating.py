from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.agents import get_agent_profile
from app.config import AgentConfig, EvidenceState
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry


class DummyLLMClient:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config

    def complete(
        self,
        system_parts,
        messages,
        tools,
        agent_profile,
        stream=False,
        on_text_delta=None,
        tool_choice="auto",
    ):
        return {
            "mode": "final",
            "message": "subagent finished",
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "total_tokens": 2,
                "latency_ms": 1,
                "estimated_cost_usd": 0.0,
                "model_name": agent_profile.model_name or self.config.model_name,
                "provider_family": "openai",
            },
        }


class EvidenceGatingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-evidence-tests-"))
        (self.tempdir / "demo.txt").write_text("hello old\n", encoding="utf-8")
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.store = SessionStore(self.config.resolved_session_dir, workspace=self.tempdir)
        self.registry = ToolRegistry(self.config, confirm_policy="never", session_mode="build")

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _persist_evidence(self, session_id: str, evidence: EvidenceState):
        record = self.store.load_record(session_id)
        record.info.evidence = evidence
        self.store.save_record(session_id, record)
        self.registry.evidence_state = evidence.model_copy(deep=True)
        return record.info.evidence

    def _set_evidence(self, evidence: EvidenceState, session_id: str = "demo") -> None:
        record = self.store.load_record(session_id)
        record.info.evidence = evidence
        self.store.save_record(session_id, record)
        self.registry.set_evidence_state(evidence, persist_callback=lambda updated: self._persist_evidence(session_id, updated))

    def _context(self, session_id: str = "demo"):
        return self.registry.make_context(session_id, [])

    def test_build_mode_blocks_apply_patch_without_localized_evidence(self) -> None:
        self._set_evidence(EvidenceState())

        result = self.registry.execute("apply_patch", {"patch_id": "missing"}, self._context())

        self.assertFalse(result.ok)
        self.assertIn("phase=localize", result.content)
        self.assertIn("candidate_files", result.content)
        self.assertIn("root_cause", result.content)

    def test_localize_phase_with_low_confidence_still_blocks_writes(self) -> None:
        self._set_evidence(
            EvidenceState(
                phase="localize",
                candidate_files=["demo.txt"],
                candidate_symbols=["fix_demo"],
                root_cause="Need to update demo text.",
                confidence=0.4,
            )
        )

        result = self.registry.execute("write_file", {"path": "demo.txt", "content": "updated\n"}, self._context())

        self.assertFalse(result.ok)
        self.assertIn("phase=localize", result.content)
        self.assertIn("confidence >= 0.7", result.content)

    def test_propose_patch_phase_allows_preview_but_not_apply_without_phase_transition(self) -> None:
        evidence = EvidenceState(
            phase="propose_patch",
            candidate_files=["demo.txt"],
            candidate_symbols=["demo.txt"],
            root_cause="The greeting string is outdated.",
            confidence=0.9,
            verification_plan=["Read demo.txt", "Confirm only the greeting changes"],
            patch_plan="Replace 'old' with 'new' in demo.txt.",
        )
        self._set_evidence(evidence)

        visible = [item["function"]["name"] for item in self.registry.describe()]
        self.assertIn("preview_patch", visible)
        self.assertNotIn("apply_patch", visible)

        preview = self.registry.execute(
            "preview_patch",
            {"path": "demo.txt", "old_text": "old", "new_text": "new"},
            self._context(),
        )
        self.assertTrue(preview.ok)

        apply_result = self.registry.execute("apply_patch", {"patch_id": "missing"}, self._context())
        self.assertFalse(apply_result.ok)
        self.assertIn("preview the change", apply_result.content)

    def test_preview_patch_allows_relevant_newly_discovered_file_and_expands_candidates(self) -> None:
        (self.tempdir / "helper.txt").write_text("helper old\n", encoding="utf-8")
        evidence = EvidenceState(
            phase="propose_patch",
            candidate_files=["demo.txt"],
            observed_files=[str((self.tempdir / "helper.txt").resolve())],
            candidate_symbols=["helper"],
            root_cause="Helper integration also needs the updated greeting.",
            confidence=0.8,
            verification_plan=["Read helper.txt"],
            patch_plan="Update helper.txt to keep helper output aligned with the greeting change.",
        )
        self._set_evidence(evidence)

        preview = self.registry.execute(
            "preview_patch",
            {"path": "helper.txt", "old_text": "old", "new_text": "new"},
            self._context(),
        )

        self.assertTrue(preview.ok)
        updated = self.store.load_record("demo").info.evidence
        self.assertIn(str((self.tempdir / "helper.txt").resolve()), updated.candidate_files)

    def test_apply_patch_succeeds_after_preview_when_evidence_is_ready(self) -> None:
        evidence = EvidenceState(
            phase="apply_patch",
            candidate_files=["demo.txt"],
            candidate_symbols=["demo.txt"],
            root_cause="The greeting string is outdated.",
            confidence=0.9,
            verification_plan=["Read demo.txt", "Confirm only the greeting changes"],
            patch_plan="Replace 'old' with 'new' in demo.txt.",
        )
        self._set_evidence(evidence)

        preview = self.registry.execute(
            "preview_patch",
            {"path": "demo.txt", "old_text": "old", "new_text": "new"},
            self._context(),
        )
        self.assertTrue(preview.ok)
        patch_id_line = next(line for line in preview.content.splitlines() if line.startswith("patch_id: "))
        patch_id = patch_id_line.split(": ", 1)[1]

        result = self.registry.execute("apply_patch", {"patch_id": patch_id}, self._context())

        self.assertTrue(result.ok)
        self.assertIn("applied patch", result.content)
        self.assertEqual((self.tempdir / "demo.txt").read_text(encoding="utf-8"), "hello new\n")

    def test_update_evidence_persists_session_state(self) -> None:
        self._set_evidence(EvidenceState())

        result = self.registry.execute(
            "update_evidence",
            {
                "phase": "localize",
                "candidate_files": ["demo.txt"],
                "candidate_symbols": ["demo.txt"],
                "root_cause": "Need to inspect demo.txt.",
                "confidence": 0.6,
                "verification_plan": ["Read demo.txt"],
            },
            self._context(),
        )

        self.assertTrue(result.ok)
        persisted = self.store.load_record("demo").info.evidence
        self.assertEqual(persisted.phase, "localize")
        self.assertEqual(persisted.candidate_files, ["demo.txt"])
        self.assertAlmostEqual(persisted.confidence, 0.6)
        self.assertIn("validation_summary: none", result.content)

    def test_task_subagent_inherits_evidence_and_cannot_bypass_write_gate(self) -> None:
        config = self.config.model_copy(
            update={
                "project_agents": {
                    "writer": {
                        "mode": "subagent",
                        "prompt": "Implement carefully.",
                        "visible_tools": ["read_file", "write_file", "apply_patch", "update_evidence"],
                    }
                }
            }
        )
        registry = ToolRegistry(config, confirm_policy="never", session_mode="build")
        store = SessionStore(config.resolved_session_dir, workspace=self.tempdir)
        evidence = EvidenceState(phase="localize")
        parent_record = store.load_record("parent")
        parent_record.info.evidence = evidence
        store.save_record("parent", parent_record)
        registry.set_evidence_state(evidence, persist_callback=lambda updated: updated)
        context = registry.make_context("parent", [])

        with patch("app.agent.LLMClient", DummyLLMClient):
            result = registry.execute(
                "task",
                {
                    "description": "delegate implementation",
                    "prompt": "Try to update demo.txt",
                    "subagent_type": "writer",
                },
                context,
            )

        self.assertTrue(result.ok)
        child_id = str(result.metadata["child_session_id"])
        self.assertEqual(str(result.metadata["task_status"]), "completed")
        child_record = store.load_record(child_id)
        self.assertEqual(child_record.info.evidence.phase, "localize")

        child_config = config.model_copy(update={"agent_name": "writer"})
        child_registry = ToolRegistry(child_config, confirm_policy="never", session_mode=child_record.info.mode)
        child_registry.agent_profile = get_agent_profile(child_config, "writer")
        child_registry.set_evidence_state(child_record.info.evidence)
        child_result = child_registry.execute(
            "write_file",
            {"path": "demo.txt", "content": "bypass\n"},
            child_registry.make_context(child_id, []),
        )
        self.assertFalse(child_result.ok)
        self.assertIn("recoverable_blocked", child_result.content.lower())


if __name__ == "__main__":
    unittest.main()
