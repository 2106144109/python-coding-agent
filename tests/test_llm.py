from __future__ import annotations

import unittest

from app.config import AgentConfig
from app.domain.provider import LLMClient
from app.provider_transform import ProviderTransform


class LLMTests(unittest.TestCase):
    def test_safe_json_loads_repairs_truncated_payload(self) -> None:
        client = LLMClient(AgentConfig(OPENAI_API_KEY="test-key"))

        parsed = client._safe_json_loads('{"path":"README.md"')

        self.assertEqual(parsed["path"], "README.md")

    def test_safe_json_loads_falls_back_to_raw(self) -> None:
        client = LLMClient(AgentConfig(OPENAI_API_KEY="test-key"))

        parsed = client._safe_json_loads("{not-json")

        self.assertIn("_raw", parsed)

    def test_build_usage_payload_supports_input_output_fields(self) -> None:
        client = LLMClient(AgentConfig(OPENAI_API_KEY="test-key"))

        usage = client._build_usage_payload(
            raw_usage={"input_tokens": 12, "output_tokens": 5},
            latency_ms=44,
            model_name="gpt-4.1-mini",
            provider_family="openai",
        )

        self.assertEqual(usage["input_tokens"], 12)
        self.assertEqual(usage["output_tokens"], 5)
        self.assertEqual(usage["total_tokens"], 17)

    def test_extract_textual_tool_call_for_deepseek_dsml(self) -> None:
        client = LLMClient(AgentConfig(OPENAI_API_KEY="test-key", MODEL_NAME="deepseek-chat"))
        content = """Let me inspect the file.
<tool_calls>
<invoke name="read_file">
<parameter name="path">django/forms/fields.py</parameter>
<parameter name="start">155</parameter>
<parameter name="end">180</parameter>
</invoke>
</tool_calls>"""

        parsed = client._extract_textual_tool_call(
            content,
            ProviderTransform(model_name="deepseek-chat", base_url="https://api.deepseek.com"),
            "auto",
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["mode"], "tool")
        self.assertEqual(parsed["tool_name"], "read_file")
        self.assertEqual(parsed["tool_arguments"]["path"], "django/forms/fields.py")
        self.assertEqual(parsed["tool_arguments"]["start"], "155")
        self.assertNotIn("<tool_calls>", parsed["message"])

    def test_extract_textual_tool_call_with_prefixed_dsml_tags(self) -> None:
        client = LLMClient(AgentConfig(OPENAI_API_KEY="test-key", MODEL_NAME="deepseek-chat"))
        content = """<����DSML����tool_calls>
<����DSML����invoke name="bash">
<����DSML����parameter name="command" string="true">rg "UsernameField" django/contrib/auth/forms.py</����DSML����parameter>
</����DSML����invoke>
</����DSML����tool_calls>"""

        parsed = client._extract_textual_tool_call(
            content,
            ProviderTransform(model_name="deepseek-chat", base_url="https://api.deepseek.com"),
            "auto",
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["tool_name"], "bash")
        self.assertEqual(parsed["tool_arguments"]["command"], 'rg "UsernameField" django/contrib/auth/forms.py')


if __name__ == "__main__":
    unittest.main()
