from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path


@dataclass
class TruncationResult:
    content: str
    truncated: bool
    original_chars: int
    preview_chars: int
    stored_path: Path | None = None
    total_lines: int = 0


class TruncationManager:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def truncate_text(
        self,
        content: str,
        limit: int,
        session_id: str,
        tool_name: str,
        suffix: str = "txt",
    ) -> TruncationResult:
        """Keep short output verbatim; spill oversized output to disk with a head+tail preview.

        Keeping both head (60%) and tail (40%) prevents losing error stack traces
        and pytest failure summaries that appear at the end of long logs.
        """
        total_lines = content.count("\n") + (1 if content else 0)
        if len(content) <= limit:
            return TruncationResult(
                content=content,
                truncated=False,
                original_chars=len(content),
                preview_chars=len(content),
                total_lines=total_lines,
            )

        stored_path = self._store_full_output(content, session_id, tool_name, suffix)
        head_chars = max(1, int(limit * 0.6))
        tail_chars = max(0, limit - head_chars)
        omitted_chars = len(content) - head_chars - tail_chars

        head = content[:head_chars]
        tail = content[-tail_chars:] if tail_chars > 0 else ""
        preview_parts = [
            head,
            f"\n...[truncated {omitted_chars} chars out of {len(content)} total ({total_lines} lines)]...\n",
        ]
        if tail:
            preview_parts.append(tail)
            preview_parts.append("\n")
        preview_parts.extend(
            [
                f"full_output_path: {stored_path}",
                f"total_lines: {total_lines}",
                "Use read_file with start_line and end_line on this path to inspect specific sections.",
            ]
        )
        return TruncationResult(
            content="".join(preview_parts),
            truncated=True,
            original_chars=len(content),
            preview_chars=head_chars + tail_chars,
            stored_path=stored_path,
            total_lines=total_lines,
        )

    def _store_full_output(self, content: str, session_id: str, tool_name: str, suffix: str) -> Path:
        safe_session = session_id or "default"
        safe_tool = tool_name.replace("/", "_").replace("\\", "_")
        directory = self.root / "truncation" / safe_session
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{safe_tool}-{uuid.uuid4().hex[:8]}.{suffix}"
        path.write_text(content, encoding="utf-8")
        return path
