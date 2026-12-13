---
name: agent-learning
description: Guide the user through this repository as a learning project for coding agent architecture.
---

Use this skill when the user wants to understand, explain, or extend this coding agent project.

Workflow:

1. Start from the runtime path: `main.py`, `app/agent.py`, `app/processor.py`, `app/llm.py`.
2. For tool behavior, inspect `app/domain/tool/definitions.py` and `app/domain/tool/registry.py`.
3. For safety behavior, inspect `app/domain/permission/__init__.py` and the evidence checks in the registry.
4. For memory behavior, inspect `app/session.py`, `app/message_v2.py`, `app/session_compaction.py`, and `app/truncation.py`.
5. For extension behavior, inspect `app/custom_tools.py`, `app/mcp_client.py`, and `app/server.py`.

When explaining code, connect every concept to a runnable test in `tests/`. Prefer small experiments that add one narrow capability, one test, and one short note.
