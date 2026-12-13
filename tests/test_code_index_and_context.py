from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from app.agents import get_agent_profile
from app.config import AgentConfig, EvidenceState
from app.domain.code_index import RepoCodeIndex, tokenize_code
from app.domain.runtime.processor import SessionProcessor
from app.domain.session import SessionStore
from app.domain.tool import ToolRegistry
from app.message_v2 import AssistantMessage, TextPart, ToolPart, ToolStateCompleted, ToolStateError, UserMessage, message_to_chat_records
from app.session_compaction import ContextBudgetHook, SessionCompactionService, estimate_context_tokens, estimate_text_tokens
from app.truncation import TruncationManager


class CodeIndexAndHybridRAGTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-code-index-tests-"))
        (self.tempdir / "auth").mkdir()
        (self.tempdir / "auth" / "token_service.py").write_text(
            "\n".join(
                [
                    '"""Authentication token management."""',
                    "",
                    "class TokenValidator:",
                    '    """Validates JWT access tokens and checks expiration."""',
                    "",
                    "    def verify_jwt_signature(self, token: str, secret: str) -> bool:",
                    "        return bool(token and secret)",
                    "",
                    "    def refresh_expired_token(self, refresh_token: str) -> str:",
                    "        return f'new:{refresh_token}'",
                ]
            ),
            encoding="utf-8",
        )
        (self.tempdir / "billing.py").write_text(
            "\n".join(
                [
                    "def calculate_invoice_total(items: list[float], tax_rate: float) -> float:",
                    '    """Compute invoice total with tax."""',
                    "    return sum(items) * (1.0 + tax_rate)",
                ]
            ),
            encoding="utf-8",
        )
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")

    def tearDown(self) -> None:
        self.tools.close()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_tokenize_code_splits_camel_and_snake_case(self) -> None:
        tokens = tokenize_code("SessionProcessor.verify_jwt_signature")
        self.assertEqual(tokens, ["session", "processor", "verify", "jwt", "signature"])

    def test_repo_map_tool_outputs_compact_ast_outline(self) -> None:
        ctx = self.tools.make_context("s-map", [])
        res = self.tools.execute("repo_map", {}, ctx)
        self.assertTrue(res.ok, res.content)
        self.assertIn("auth/token_service.py:", res.content)
        self.assertIn("class TokenValidator (L3-L10)", res.content)
        self.assertIn("def verify_jwt_signature(self, token, secret)", res.content)
        self.assertIn("billing.py:", res.content)
        self.assertTrue(self.tools.is_concurrency_safe("repo_map"))

    def test_code_search_hybrid_ranks_exact_symbol_and_concept_top(self) -> None:
        index = RepoCodeIndex(self.tempdir)
        hits = index.search("verify_jwt_signature", top_k=3)
        self.assertTrue(hits)
        self.assertEqual(hits[0].symbol.name, "TokenValidator.verify_jwt_signature")
        self.assertEqual(hits[0].symbol.path, "auth/token_service.py")

        ctx = self.tools.make_context("s-search", [])
        res = self.tools.execute("code_search", {"query": "invoice tax total"}, ctx)
        self.assertTrue(res.ok, res.content)
        self.assertIn("billing.py:1-3", res.content)
        self.assertIn("calculate_invoice_total", res.content)
        self.assertTrue(self.tools.is_concurrency_safe("code_search"))

    def test_read_file_supports_line_range_paging(self) -> None:
        ctx = self.tools.make_context("s-page", [])
        res = self.tools.execute("read_file", {"path": "auth/token_service.py", "start_line": 6, "end_line": 8}, ctx)
        self.assertTrue(res.ok, res.content)
        self.assertIn("lines 6-8 of 10", res.content)
        self.assertIn("6:     def verify_jwt_signature", res.content)
        self.assertNotIn("refresh_expired_token", res.content)


class HeadTailTruncationAndCompactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-context-tests-"))
        self.config = AgentConfig(OPENAI_API_KEY="test-key", WORKSPACE_DIR=self.tempdir)
        self.sessions = SessionStore(self.config.resolved_session_dir, workspace=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_head_tail_truncation_preserves_error_traceback_at_tail(self) -> None:
        manager = TruncationManager(self.config.resolved_session_dir)
        log_text = "START_MARKER\n" + ("normal log line\n" * 100) + "AssertionError: expected 42 got 41\n"
        result = manager.truncate_text(log_text, limit=200, session_id="s-trunc", tool_name="bash")

        self.assertTrue(result.truncated)
        self.assertIn("START_MARKER", result.content)
        self.assertIn("AssertionError: expected 42 got 41", result.content)
        self.assertIn("start_line and end_line", result.content)
        self.assertIsNotNone(result.stored_path)
        self.assertTrue(result.stored_path.exists())

    def test_structured_compaction_preserves_goal_evidence_errors_and_summary(self) -> None:
        record = self.sessions.load_record("s-compact")
        record.info.evidence = EvidenceState(
            phase="propose_patch",
            candidate_files=["billing.py"],
            observed_files=["billing.py"],
            candidate_symbols=["calculate_invoice_total"],
            root_cause="Tax rate applied twice",
            confidence=0.9,
            patch_plan="Fix multiplication in calculate_invoice_total",
            verification_plan=["Run billing tests"],
        )
        record.messages.append(
            UserMessage(agent_name="build", model_name="m", parts=[TextPart(text="Fix double tax calculation bug")])
        )
        for idx in range(10):
            state = (
                ToolStateError(input={"i": idx}, error=f"AssertionError in step {idx}")
                if idx == 2
                else ToolStateCompleted(input={"i": idx}, output=f"ok output {idx}", title="read_file")
            )
            record.messages.append(
                AssistantMessage(
                    parent_id="p",
                    agent_name="build",
                    model_name="m",
                    parts=[ToolPart(call_id=f"c{idx}", tool="read_file" if idx != 2 else "bash", state=state)],
                )
            )
        self.sessions.save_record("s-compact", record)

        service = SessionCompactionService(self.sessions, summarizer=lambda _txt: "Checked billing.py and reproduced double-tax error.")
        status = service.compact("s-compact", auto=True, overflow=False, keep_recent=4)
        self.assertEqual(status, "continue")

        compacted = self.sessions.load_record("s-compact")
        self.assertEqual(len(compacted.messages), 5)  # 1 compaction summary + 4 recent verbatim
        digest_text = compacted.messages[0].parts[1].text
        self.assertIn("Fix double tax calculation bug", digest_text)
        self.assertIn("Tax rate applied twice", digest_text)
        self.assertIn("AssertionError in step 2", digest_text)
        self.assertIn("reproduced double-tax error", digest_text)

    def test_layer2_backward_pruning_protects_recent_and_preserves_raw_audit_log(self) -> None:
        record = self.sessions.load_record("s-prune")
        big_output = "line of source code\n" * 120  # ~2400 chars (~600 tokens)
        for idx in range(5):
            record.messages.append(
                AssistantMessage(
                    parent_id="p",
                    agent_name="build",
                    model_name="m",
                    parts=[
                        ToolPart(
                            call_id=f"c{idx}",
                            tool="read_file",
                            state=ToolStateCompleted(
                                input={"path": f"file_{idx}.py"},
                                output=big_output,
                                title="read_file",
                                metadata={"path": f"file_{idx}.py"},
                            ),
                        )
                    ],
                )
            )
        self.sessions.save_record("s-prune", record)

        before_tokens = estimate_context_tokens([], message_to_chat_records(record.messages))
        service = SessionCompactionService(self.sessions)
        res = service.prune_tool_outputs("s-prune", protect_tokens=700, min_output_chars=400, min_savings_tokens=100)

        self.assertGreaterEqual(res.pruned_count, 3)
        self.assertGreater(res.saved_tokens, 1000)

        reloaded = self.sessions.load_record("s-prune")
        # Newest tool output (idx=4) is inside protection window and untouched
        self.assertIsNone(reloaded.messages[-1].parts[0].state.compacted_at)
        # Oldest tool output (idx=0) is stamped compacted_at, while raw output remains intact on disk
        self.assertIsNotNone(reloaded.messages[0].parts[0].state.compacted_at)
        self.assertEqual(reloaded.messages[0].parts[0].state.output, big_output)

        # Rendered chat records use tiny breadcrumb and drastically shrink tokens
        rendered = message_to_chat_records(reloaded.messages)
        after_tokens = estimate_context_tokens([], rendered)
        self.assertLess(after_tokens, before_tokens * 0.5)
        self.assertIn("[Pruned tool output: read_file", rendered[1]["content"])

    def test_layer2_hysteresis_skips_tiny_savings_to_protect_kv_cache(self) -> None:
        record = self.sessions.load_record("s-hyst")
        for idx in range(3):
            record.messages.append(
                AssistantMessage(
                    parent_id="p",
                    agent_name="build",
                    model_name="m",
                    parts=[
                        ToolPart(
                            call_id=f"c{idx}",
                            tool="read_file",
                            state=ToolStateCompleted(input={"path": f"f{idx}.py"}, output="x" * 500, title="read_file"),
                        )
                    ],
                )
            )
        self.sessions.save_record("s-hyst", record)
        res = SessionCompactionService(self.sessions).prune_tool_outputs(
            "s-hyst", protect_tokens=100, min_output_chars=400, min_savings_tokens=5000
        )
        self.assertEqual(res.pruned_count, 0)
        self.assertEqual(res.skipped_reason, "below_min_savings_threshold")

    def test_non_destructive_anchor_and_incremental_compaction_merge(self) -> None:
        record = self.sessions.load_record("s-anchor")
        record.messages.append(
            UserMessage(agent_name="build", model_name="m", parts=[TextPart(text="Implement OAuth2 PKCE login")])
        )
        record.messages.append(
            AssistantMessage(
                parent_id="p",
                agent_name="build",
                model_name="m",
                parts=[ToolPart(call_id="e1", tool="bash", state=ToolStateError(input={}, error="Legacy OAuth1 library deprecated"))],
            )
        )
        for idx in range(8):
            record.messages.append(
                UserMessage(agent_name="build", model_name="m", parts=[TextPart(text=f"follow-up turn {idx}")])
            )
        self.sessions.save_record("s-anchor", record)

        service = SessionCompactionService(self.sessions)
        self.assertEqual(service.compact("s-anchor", auto=True, keep_recent=4, non_destructive=True), "continue")
        after_first = self.sessions.load_record("s-anchor")
        # Non-destructive: original 10 messages remain + 1 compaction anchor = 11 total on disk
        self.assertEqual(len(after_first.messages), 11)
        # Rendered chat records start strictly at the compaction anchor (1 anchor + 4 recent = 5)
        rendered_first = message_to_chat_records(after_first.messages)
        self.assertEqual(len(rendered_first), 5)
        self.assertIn("Implement OAuth2 PKCE login", rendered_first[0]["content"])
        self.assertIn("Legacy OAuth1 library deprecated", rendered_first[0]["content"])

        # Add more turns and compact a second time -> prior goal & rejected approach carry forward incrementally!
        for idx in range(6):
            after_first.messages.append(
                UserMessage(agent_name="build", model_name="m", parts=[TextPart(text=f"second wave {idx}")])
            )
        self.sessions.save_record("s-anchor", after_first)
        self.assertEqual(service.compact("s-anchor", auto=True, keep_recent=3, non_destructive=True), "continue")

        after_second = self.sessions.load_record("s-anchor")
        rendered_second = message_to_chat_records(after_second.messages)
        self.assertEqual(len(rendered_second), 4)  # 1 new anchor + 3 recent
        self.assertIn("Implement OAuth2 PKCE login", rendered_second[0]["content"])
        self.assertIn("Legacy OAuth1 library deprecated", rendered_second[0]["content"])

    def test_context_budget_hook_prefers_layer2_prune_before_layer3_escalation(self) -> None:
        # Heavy old tool outputs -> Layer 2 pruning alone should suffice without triggering Layer 3!
        record = self.sessions.load_record("s-budget-l2")
        record.messages.append(
            UserMessage(agent_name="build", model_name="m", parts=[TextPart(text="Initial long request")])
        )
        big_chunk = "x" * 2400  # ~600 tokens each
        for idx in range(6):
            record.messages.append(
                AssistantMessage(
                    parent_id="p",
                    agent_name="build",
                    model_name="m",
                    parts=[
                        ToolPart(
                            call_id=f"c{idx}",
                            tool="read_file",
                            state=ToolStateCompleted(input={"path": f"f{idx}.py"}, output=big_chunk, title="read_file"),
                        )
                    ],
                )
            )
        self.sessions.save_record("s-budget-l2", record)

        seen_tokens: list[int] = []

        class CapturingLLM:
            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                seen_tokens.append(estimate_context_tokens(system_parts, messages))
                return {
                    "mode": "final",
                    "message": "Done after Layer 2 prune.",
                    "usage": {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60, "latency_ms": 1, "estimated_cost_usd": 0.0},
                }

        tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        try:
            hook = ContextBudgetHook(
                self.sessions,
                context_window_tokens=4000,
                trigger_ratio=0.60,
                compact_ratio=0.85,
                protect_tokens=700,
                min_prune_savings=200,
                max_compactions_per_run=1,
            )
            processor = SessionProcessor(
                self.config,
                CapturingLLM(),  # type: ignore[arg-type]
                tools,
                self.sessions,
                get_agent_profile(self.config, "build"),
                hooks=[hook],
            )
            result = processor.run("Continue", session_id="s-budget-l2", previous_mode="build", active_mode="build", stream=False)
            self.assertEqual(result, "Done after Layer 2 prune.")
            self.assertEqual(hook.prunes_done, 1)
            self.assertGreaterEqual(hook.pruned_tool_outputs, 4)
            self.assertEqual(hook.compactions_done, 0)  # Layer 2 solved it; no Layer 3 needed!
            self.assertLess(seen_tokens[0], 3400)
        finally:
            tools.close()

    def test_context_budget_hook_escalates_to_layer3_when_pruning_insufficient(self) -> None:
        # Pure long user dialogue (no prunable tool outputs) -> must escalate to Layer 3 non-destructive anchor
        record = self.sessions.load_record("s-budget-l3")
        for idx in range(10):
            record.messages.append(
                UserMessage(agent_name="build", model_name="m", parts=[TextPart(text=f"turn {idx}: " + ("word " * 120))])
            )
        self.sessions.save_record("s-budget-l3", record)

        seen_message_counts: list[int] = []

        class CapturingLLM:
            def complete(self, system_parts, messages, tools, agent_profile, **kwargs):
                seen_message_counts.append(len(messages))
                return {
                    "mode": "final",
                    "message": "Done after Layer 3 escalation.",
                    "usage": {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60, "latency_ms": 1, "estimated_cost_usd": 0.0},
                }

        tools = ToolRegistry(self.config, confirm_policy="never", session_mode="build")
        try:
            hook = ContextBudgetHook(
                self.sessions,
                context_window_tokens=1200,
                trigger_ratio=0.50,
                compact_ratio=0.65,
                max_compactions_per_run=1,
                keep_recent=4,
            )
            processor = SessionProcessor(
                self.config,
                CapturingLLM(),  # type: ignore[arg-type]
                tools,
                self.sessions,
                get_agent_profile(self.config, "build"),
                hooks=[hook],
            )
            result = processor.run("Continue", session_id="s-budget-l3", previous_mode="build", active_mode="build", stream=False)
            self.assertEqual(result, "Done after Layer 3 escalation.")
            self.assertEqual(hook.compactions_done, 1)
            self.assertEqual(seen_message_counts[0], 5)  # 1 anchor + 4 recent
            # Audit log on disk is still append-only and intact!
            self.assertGreaterEqual(len(self.sessions.load_record("s-budget-l3").messages), 12)
        finally:
            tools.close()

    def test_estimate_text_tokens_handles_ascii_and_cjk(self) -> None:
        self.assertGreater(estimate_text_tokens("你好世界，这是一个测试"), 5)
        self.assertGreater(estimate_text_tokens("def hello_world(): return 42"), 5)


if __name__ == "__main__":
    unittest.main()
