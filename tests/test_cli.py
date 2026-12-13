from __future__ import annotations

import unittest

from app.domain.session import SessionInfo
from main import _chat_prompt_label, _chat_status_lines, parse_args


class CLITests(unittest.TestCase):
    def test_parse_chat_subcommand(self) -> None:
        args = parse_args(["chat", "--session", "demo", "--mode", "plan"])

        self.assertEqual(args.command, "chat")
        self.assertEqual(args.session, "demo")
        self.assertEqual(args.mode, "plan")

    def test_bare_prompt_still_maps_to_run(self) -> None:
        args = parse_args(["Inspect this repo"])

        self.assertEqual(args.command, "run")
        self.assertEqual(args.prompt, "Inspect this repo")

    def test_parse_tui_subcommand(self) -> None:
        args = parse_args(["tui", "--session", "demo", "--api-url", "http://127.0.0.1:9000", "--no-auto-start"])

        self.assertEqual(args.command, "tui")
        self.assertEqual(args.session, "demo")
        self.assertEqual(args.api_url, "http://127.0.0.1:9000")
        self.assertTrue(args.no_auto_start)

    def test_chat_helpers_reflect_pending_question_state(self) -> None:
        info = SessionInfo(id="demo", title="Demo", directory=".", awaiting_input=True, pending_question="Pick a file?")

        self.assertEqual(_chat_prompt_label(info), "answer> ")
        self.assertTrue(any("Pick a file?" in line for line in _chat_status_lines(info)))


if __name__ == "__main__":
    unittest.main()
