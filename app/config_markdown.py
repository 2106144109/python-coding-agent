from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


FILE_REGEX = re.compile(r"(?<![\w`])@(\.?[^\s`,.]*(?:\.[^\s`,.]+)*)")
SHELL_REGEX = re.compile(r"!`([^`]+)`")
FRONTMATTER_REGEX = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?", re.MULTILINE)


class FrontmatterError(Exception):
    pass


@dataclass
class ParsedMarkdown:
    data: dict[str, str]
    content: str


def files(template: str) -> list[re.Match[str]]:
    return list(FILE_REGEX.finditer(template))


def shell(template: str) -> list[re.Match[str]]:
    return list(SHELL_REGEX.finditer(template))


def fallback_sanitization(content: str) -> str:
    match = FRONTMATTER_REGEX.match(content)
    if not match:
        return content
    frontmatter = match.group(1)
    lines = frontmatter.splitlines()
    result: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[:1].isspace():
            result.append(line)
            continue
        key_value = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", line)
        if not key_value:
            result.append(line)
            continue
        key = key_value.group(1)
        value = key_value.group(2).strip()
        if value in {"", ">", "|"} or value.startswith('"') or value.startswith("'"):
            result.append(line)
            continue
        if ":" in value:
            result.append(f"{key}: |-")
            result.append(f"  {value}")
            continue
        result.append(line)
    sanitized = "\n".join(result)
    return content.replace(frontmatter, sanitized, 1)


def parse(path: str | Path) -> ParsedMarkdown:
    file_path = Path(path)
    raw = file_path.read_text(encoding="utf-8")
    return parse_text(raw)


def parse_text(raw: str) -> ParsedMarkdown:
    try:
        return _parse_text(raw)
    except FrontmatterError:
        return _parse_text(fallback_sanitization(raw))


def _parse_text(content: str) -> ParsedMarkdown:
    match = FRONTMATTER_REGEX.match(content)
    if not match:
        return ParsedMarkdown(data={}, content=content)
    frontmatter = match.group(1)
    body = content[match.end():]
    try:
        data = _parse_frontmatter(frontmatter)
    except Exception as exc:
        raise FrontmatterError(str(exc)) from exc
    return ParsedMarkdown(data=data, content=body)


def _parse_frontmatter(frontmatter: str) -> dict[str, str]:
    data: dict[str, str] = {}
    lines = frontmatter.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        index += 1
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
        if not match:
            continue
        key = match.group(1)
        value = match.group(2).strip()
        if value in {"|", "|-", ">", ">-"}:
            block: list[str] = []
            while index < len(lines):
                candidate = lines[index]
                if candidate.startswith("  ") or candidate.startswith("\t"):
                    block.append(candidate.lstrip())
                    index += 1
                    continue
                break
            data[key] = "\n".join(block).strip()
            continue
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        data[key] = value
    return data
