from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.agents import get_agent_profile
from app.config import AgentConfig, EvidenceState
from app.domain.provider import LLMClient, is_retryable_llm_error
from app.domain.session import build_session_store
from app.domain.session.sqlite_store import SQLiteSessionStore
from app.message_v2 import AssistantMessage, TextPart, UserMessage


class _FakeStatusError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class SQLiteSessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="agent-sqlite-tests-"))
        self.store = SQLiteSessionStore(self.tempdir, workspace=self.tempdir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def test_wal_mode_enabled_and_crud_lifecycle(self) -> None:
        with sqlite3.connect(str(self.store.db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")

        u1 = UserMessage(agent_name="build", model_name="m", parts=[TextPart(text="hello")])
        a1 = AssistantMessage(parent_id=u1.id, agent_name="build", model_name="m", parts=[TextPart(text="world")])
        self.store.append_message("s1", u1)
        self.store.append_message("s1", a1)

        loaded = self.store.load_record("s1")
        self.assertEqual(len(loaded.messages), 2)
        self.assertEqual(loaded.messages[0].id, u1.id)
        self.assertEqual(loaded.messages[1].id, a1.id)

        forked = self.store.fork_session("s1", "s1-fork", title="Forked")
        self.assertEqual(forked.info.parent_session_id, "s1")
        self.assertEqual(len(self.store.list_children("s1")), 1)

        self.store.request_abort("s1")
        self.assertTrue(self.store.consume_abort("s1"))
        self.assertFalse(self.store.consume_abort("s1"))

        page = self.store.list_message_page("s1", limit=1)
        self.assertEqual(len(page.messages), 1)
        self.assertTrue(page.has_more_before)

        retry_text = self.store.prepare_retry("s1")
        self.assertEqual(retry_text, "hello")
        self.assertEqual(len(self.store.load_messages("s1")), 0)

        self.store.clear("s1-fork")
        self.assertEqual(len(self.store.list_children("s1")), 0)

    def test_indexed_query_sessions_by_phase_and_mode(self) -> None:
        r1 = self.store.load_record("sess-validate")
        r1.info.mode = "build"
        r1.info.evidence = EvidenceState(phase="validate")
        self.store.save_record("sess-validate", r1)

        r2 = self.store.load_record("sess-plan")
        r2.info.mode = "plan"
        r2.info.awaiting_input = True
        r2.info.evidence = EvidenceState(phase="localize")
        self.store.save_record("sess-plan", r2)

        self.assertEqual([s.id for s in self.store.query_sessions(evidence_phase="validate")], ["sess-validate"])
        self.assertEqual([s.id for s in self.store.query_sessions(mode="plan", awaiting_input=True)], ["sess-plan"])

    def test_concurrent_multithreaded_appends_lose_zero_messages(self) -> None:
        errors: list[Exception] = []

        def _worker(worker_id: int) -> None:
            try:
                for i in range(5):
                    msg = UserMessage(agent_name="build", model_name="m", parts=[TextPart(text=f"w{worker_id}-{i}")])
                    self.store.append_message("concurrent-s", msg)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(wid,)) for wid in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.load_messages("concurrent-s")), 30)

    def test_build_session_store_selects_sqlite_backend(self) -> None:
        built = build_session_store(self.tempdir, workspace=self.tempdir, backend="sqlite")
        self.assertIsInstance(built, SQLiteSessionStore)


class ProviderRetryAndFallbackTests(unittest.TestCase):
    def _make_response(self, text: str) -> object:
        return SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150),
            choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=[]))],
        )

    def test_retries_transient_429_with_exponential_backoff(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            MODEL_NAME="deepseek-chat",
            LLM_MAX_RETRIES=2,
            LLM_RETRY_BASE_DELAY=0.5,
        )
        delays: list[float] = []
        client = LLMClient(config, sleep_fn=delays.append)
        profile = get_agent_profile(config, "build")

        attempts = {"n": 0}

        def _create(**kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise _FakeStatusError(429, "rate limit exceeded")
            return self._make_response("recovered after retry")

        client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
        reply = client.complete(["sys"], [{"role": "user", "content": "hi"}], [], profile, stream=False)

        self.assertEqual(reply["message"], "recovered after retry")
        self.assertEqual(reply["usage"]["retry_attempts"], 2)
        self.assertGreater(reply["usage"]["estimated_cost_usd"], 0.0)
        self.assertEqual(len(delays), 2)
        self.assertGreater(delays[1], delays[0])  # exponential growth

    def test_non_retryable_context_overflow_bubbles_immediately(self) -> None:
        config = AgentConfig(OPENAI_API_KEY="test-key", MODEL_NAME="gpt-4.1-mini", LLM_MAX_RETRIES=3, LLM_RETRY_BASE_DELAY=0.1)
        delays: list[float] = []
        client = LLMClient(config, sleep_fn=delays.append)
        profile = get_agent_profile(config, "build")

        calls = {"n": 0}

        def _create(**kwargs):
            calls["n"] += 1
            raise _FakeStatusError(400, "maximum context length exceeded")

        client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
        with self.assertRaises(_FakeStatusError):
            client.complete(["sys"], [{"role": "user", "content": "hi"}], [], profile, stream=False)

        self.assertEqual(calls["n"], 1)  # zero retries!
        self.assertEqual(delays, [])
        self.assertFalse(is_retryable_llm_error(_FakeStatusError(400, "maximum context length exceeded")))

    def test_falls_back_to_secondary_model_after_exhausting_primary_retries(self) -> None:
        config = AgentConfig(
            OPENAI_API_KEY="test-key",
            MODEL_NAME="gpt-4.1",
            fallback_models=["gpt-4.1-mini"],
            LLM_MAX_RETRIES=1,
            LLM_RETRY_BASE_DELAY=0.0,
        )
        client = LLMClient(config, sleep_fn=lambda _: None)
        profile = get_agent_profile(config, "build")
        tried_models: list[str] = []

        def _create(**kwargs):
            model = kwargs["model"]
            tried_models.append(model)
            if model == "gpt-4.1":
                raise _FakeStatusError(503, "service temporarily unavailable")
            return self._make_response("served by fallback model")

        client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
        reply = client.complete(["sys"], [{"role": "user", "content": "hi"}], [], profile, stream=False)

        self.assertEqual(tried_models, ["gpt-4.1", "gpt-4.1", "gpt-4.1-mini"])
        self.assertEqual(reply["message"], "served by fallback model")
        self.assertEqual(reply["usage"]["model_name"], "gpt-4.1-mini")
        self.assertEqual(reply["usage"]["fallback_from"], "gpt-4.1")


if __name__ == "__main__":
    unittest.main()
