from __future__ import annotations

import ast
from collections import OrderedDict
import math
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

try:
    from rank_bm25 import BM25Okapi
except Exception:  # pragma: no cover - optional fallback
    BM25Okapi = None  # type: ignore[assignment]


IGNORED_DIRS = {
    ".git",
    ".agent_sessions",
    ".swebench_agent_sessions",
    ".pytest_cache",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "build",
    "dist",
    ".mypy_cache",
    ".ruff_cache",
}

LOW_PRIORITY_DIRS = {
    "tests",
    "test",
    "testing",
    "docs",
    "doc",
    "examples",
    "example",
    "migrations",
    "locale",
    "benchmarks",
}

_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: OrderedDict[tuple[str, str, int], tuple[tuple[int, int], "RepoCodeIndex"]] = OrderedDict()
_INDEX_CACHE_MAX_ENTRIES = 8


def _collect_python_files(root: Path, workspace: Path, max_files: int) -> tuple[list[Path], tuple[int, int]]:
    """Collect Python files with directory pruning and source-before-tests priority."""
    if root.is_file() and root.suffix == ".py":
        try:
            mtime = root.stat().st_mtime_ns
        except OSError:
            mtime = 0
        return [root], (1, mtime)
    if not root.is_dir():
        return [], (0, 0)

    primary: list[Path] = []
    secondary: list[Path] = []
    max_mtime = 0
    total_seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")
        )
        current_dir = Path(dirpath)
        rel_dir_parts = current_dir.relative_to(root).parts
        is_low_priority = any(part.lower() in LOW_PRIORITY_DIRS for part in rel_dir_parts)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            fpath = current_dir / fname
            total_seen += 1
            try:
                st = fpath.stat()
                if st.st_mtime_ns > max_mtime:
                    max_mtime = st.st_mtime_ns
            except OSError:
                continue
            if is_low_priority:
                secondary.append(fpath)
            else:
                primary.append(fpath)

    selected = (primary + secondary)[:max_files]
    return selected, (total_seen, max_mtime)


def get_cached_repo_index(
    workspace: Path,
    *,
    subdir: str | None = None,
    max_files: int = 1200,
) -> "RepoCodeIndex":
    """Return a cached RepoCodeIndex invalidated automatically on file count/mtime changes."""
    resolved_ws = workspace.resolve()
    root = resolved_ws if not subdir else (resolved_ws / subdir).resolve()
    try:
        root.relative_to(resolved_ws)
    except ValueError as exc:
        raise ValueError(f"path escapes workspace: {subdir}") from exc

    files, fingerprint = _collect_python_files(root, resolved_ws, max(1, max_files))
    key = (str(resolved_ws), subdir or "", max(1, max_files))
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached is not None and cached[0] == fingerprint:
            _INDEX_CACHE.move_to_end(key)
            return cached[1]

    index = RepoCodeIndex(resolved_ws, max_files=max_files)
    index.build_from_files(files)
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE[key] = (fingerprint, index)
        _INDEX_CACHE.move_to_end(key)
        while len(_INDEX_CACHE) > _INDEX_CACHE_MAX_ENTRIES:
            _INDEX_CACHE.popitem(last=False)
    return index


@dataclass(frozen=True)
class CodeSymbol:
    path: str
    kind: Literal["class", "function", "method"]
    name: str
    signature: str
    start_line: int
    end_line: int
    docstring: str = ""
    body_text: str = ""
    imports: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CodeSearchHit:
    symbol: CodeSymbol
    score: float
    bm25_score: float
    symbol_score: float
    path_score: float


def tokenize_code(text: str) -> list[str]:
    """Split identifiers (camelCase, PascalCase, snake_case) and words into lowercase tokens."""
    if not text:
        return []
    # Split camelCase / PascalCase boundaries before lowercasing
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    raw_tokens = re.findall(r"[A-Za-z0-9]+", spaced.lower())
    return [tok for tok in raw_tokens if len(tok) > 1 or tok.isdigit()]


def _format_arguments(args: ast.arguments) -> str:
    parts: list[str] = []
    for arg in args.posonlyargs:
        parts.append(arg.arg)
    if args.posonlyargs:
        parts.append("/")
    for arg in args.args:
        parts.append(arg.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for arg in args.kwonlyargs:
        parts.append(arg.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    return ", ".join(parts)


def _extract_imports(tree: ast.Module) -> tuple[str, ...]:
    imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return tuple(imports[:20])


def parse_python_symbols(file_path: Path, workspace: Path) -> list[CodeSymbol]:
    """Extract classes, functions, and methods with exact line spans using Python AST."""
    try:
        source = file_path.read_text(encoding="utf-8-sig")
    except Exception:
        return []
    try:
        tree = ast.parse(source, filename=str(file_path))
    except SyntaxError:
        return []

    rel_path = file_path.resolve().relative_to(workspace.resolve()).as_posix()
    lines = source.splitlines()
    imports = _extract_imports(tree)
    symbols: list[CodeSymbol] = []

    def _snippet(start: int, end: int, max_lines: int = 35) -> str:
        chunk = lines[max(0, start - 1) : min(len(lines), end)]
        return "\n".join(chunk[:max_lines])

    def _first_doc(node: ast.AST) -> str:
        doc = ast.get_docstring(node) or ""
        first_line = doc.strip().splitlines()[0].strip() if doc.strip() else ""
        return first_line[:160]

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases] if node.bases else []
            base_suffix = f"({', '.join(bases)})" if bases else ""
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start)
            symbols.append(
                CodeSymbol(
                    path=rel_path,
                    kind="class",
                    name=node.name,
                    signature=f"class {node.name}{base_suffix}",
                    start_line=start,
                    end_line=end,
                    docstring=_first_doc(node),
                    body_text=_snippet(start, end, max_lines=25),
                    imports=imports,
                )
            )
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                    m_start = getattr(item, "lineno", start)
                    m_end = getattr(item, "end_lineno", m_start)
                    symbols.append(
                        CodeSymbol(
                            path=rel_path,
                            kind="method",
                            name=f"{node.name}.{item.name}",
                            signature=f"{prefix} {item.name}({_format_arguments(item.args)})",
                            start_line=m_start,
                            end_line=m_end,
                            docstring=_first_doc(item),
                            body_text=_snippet(m_start, m_end, max_lines=30),
                            imports=imports,
                        )
                    )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start)
            symbols.append(
                CodeSymbol(
                    path=rel_path,
                    kind="function",
                    name=node.name,
                    signature=f"{prefix} {node.name}({_format_arguments(node.args)})",
                    start_line=start,
                    end_line=end,
                    docstring=_first_doc(node),
                    body_text=_snippet(start, end, max_lines=35),
                    imports=imports,
                )
            )

    return symbols


class RepoCodeIndex:
    """AST-based Repo Map + Hybrid BM25/Symbol-Weighted Code Search index."""

    def __init__(self, workspace: Path, *, max_files: int = 1200) -> None:
        self.workspace = workspace.resolve()
        self.max_files = max(1, max_files)
        self.symbols: list[CodeSymbol] = []
        self._corpus_tokens: list[list[str]] = []
        self._bm25: object | None = None
        self._built = False

    def build_from_files(self, py_files: list[Path]) -> int:
        symbols: list[CodeSymbol] = []
        for path in py_files[: self.max_files]:
            symbols.extend(parse_python_symbols(path, self.workspace))

        self.symbols = symbols
        self._corpus_tokens = [
            tokenize_code(f"{sym.path} {sym.name} {sym.signature} {sym.docstring} {sym.body_text}")
            for sym in symbols
        ]
        if BM25Okapi is not None and self._corpus_tokens:
            self._bm25 = BM25Okapi(self._corpus_tokens)
        else:
            self._bm25 = None
        self._built = True
        return len(self.symbols)

    def build(self, subdir: str | None = None) -> int:
        root = self.workspace if not subdir else (self.workspace / subdir).resolve()
        try:
            root.relative_to(self.workspace)
        except ValueError as exc:
            raise ValueError(f"path escapes workspace: {subdir}") from exc

        py_files, _ = _collect_python_files(root, self.workspace, self.max_files)
        return self.build_from_files(py_files)

    def render_repo_map(
        self,
        *,
        subdir: str | None = None,
        max_files: int = 40,
        max_symbols_per_file: int = 20,
    ) -> str:
        if not self._built or subdir is not None:
            self.build(subdir=subdir)
        if not self.symbols:
            return "<no Python symbols indexed>"

        grouped: dict[str, list[CodeSymbol]] = {}
        for sym in self.symbols:
            grouped.setdefault(sym.path, []).append(sym)

        lines: list[str] = []
        file_paths = sorted(grouped)[:max_files]
        for path in file_paths:
            lines.append(f"{path}:")
            syms = grouped[path][:max_symbols_per_file]
            for sym in syms:
                indent = "    " if sym.kind == "method" else "  "
                doc_hint = f"  # {sym.docstring}" if sym.docstring else ""
                lines.append(f"{indent}{sym.signature} (L{sym.start_line}-L{sym.end_line}){doc_hint}")
            if len(grouped[path]) > max_symbols_per_file:
                lines.append(f"  ... ({len(grouped[path]) - max_symbols_per_file} more symbols)")
        if len(grouped) > max_files:
            lines.append(f"... ({len(grouped) - max_files} more files omitted)")
        return "\n".join(lines)

    def search(self, query: str, *, top_k: int = 8, subdir: str | None = None) -> list[CodeSearchHit]:
        """Hybrid code retrieval combining BM25 lexical matching + AST symbol/path reranking."""
        if not self._built or subdir is not None:
            self.build(subdir=subdir)
        query_tokens = tokenize_code(query)
        if not query_tokens or not self.symbols:
            return []

        bm25_raw = self._score_bm25(query_tokens)
        max_bm25 = max(bm25_raw) if bm25_raw else 0.0
        query_lower = query.strip().lower()
        query_set = set(query_tokens)

        hits: list[CodeSearchHit] = []
        for idx, sym in enumerate(self.symbols):
            bm25_norm = (bm25_raw[idx] / max_bm25) if max_bm25 > 0 else 0.0

            # AST symbol-level relevance boost
            sym_lower = sym.name.lower()
            short_name = sym_lower.split(".")[-1]
            sym_tokens = set(tokenize_code(sym.name))
            symbol_score = 0.0
            if query_lower == sym_lower or query_lower == short_name:
                symbol_score = 3.0
            elif query_lower in sym_lower:
                symbol_score = 1.8
            elif sym_tokens:
                overlap = len(query_set & sym_tokens) / max(1, len(query_set))
                symbol_score = 1.5 * overlap

            # Path-level relevance boost
            path_tokens = set(tokenize_code(sym.path))
            path_score = 0.8 * (len(query_set & path_tokens) / max(1, len(query_set))) if path_tokens else 0.0

            combined = (1.2 * bm25_norm) + symbol_score + path_score
            if combined > 0.05:
                hits.append(
                    CodeSearchHit(
                        symbol=sym,
                        score=round(combined, 4),
                        bm25_score=round(bm25_norm, 4),
                        symbol_score=round(symbol_score, 4),
                        path_score=round(path_score, 4),
                    )
                )

        hits.sort(key=lambda item: (-item.score, item.symbol.path, item.symbol.start_line))
        return hits[: max(1, top_k)]

    def _score_bm25(self, query_tokens: list[str]) -> list[float]:
        if self._bm25 is not None:
            raw = self._bm25.get_scores(query_tokens)  # type: ignore[attr-defined]
            return [max(0.0, float(score)) for score in raw]

        # Pure-Python IDF-weighted overlap fallback when rank_bm25 is absent
        n_docs = len(self._corpus_tokens)
        doc_freq: dict[str, int] = {}
        for tokens in self._corpus_tokens:
            for tok in set(tokens):
                doc_freq[tok] = doc_freq.get(tok, 0) + 1
        scores: list[float] = []
        for tokens in self._corpus_tokens:
            if not tokens:
                scores.append(0.0)
                continue
            token_counts: dict[str, int] = {}
            for tok in tokens:
                token_counts[tok] = token_counts.get(tok, 0) + 1
            score = 0.0
            for q in query_tokens:
                tf = token_counts.get(q, 0)
                if tf:
                    df = doc_freq.get(q, 1)
                    idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                    score += idf * (tf / (tf + 1.5))
            scores.append(score)
        return scores


__all__ = [
    "CodeSearchHit",
    "CodeSymbol",
    "IGNORED_DIRS",
    "LOW_PRIORITY_DIRS",
    "RepoCodeIndex",
    "get_cached_repo_index",
    "parse_python_symbols",
    "tokenize_code",
]
