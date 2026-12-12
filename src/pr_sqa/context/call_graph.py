"""Deterministic multi-language call-graph builder with incremental disk cache."""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict, deque
from pathlib import Path

from pr_sqa.models import CallGraphImpact

_DEFAULT_IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pr-sqa",
    "build",
    "dist",
    "node_modules",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
}

_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_]\w*)\s*\(([^)]*)\)"
    r"|^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?\(([^)]*)\)\s*=>",
    re.MULTILINE,
)
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)
_GENERIC_CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_JS_GO_SKIP_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "func", "function", "typeof"}


class CallGraphIndex:
    """In-memory static call graph with incremental mtime/size disk caching."""

    def __init__(self) -> None:
        self.callees: dict[str, set[str]] = defaultdict(set)
        self.callers: dict[str, set[str]] = defaultdict(set)
        self.symbol_files: dict[str, str] = {}
        self.symbol_signatures: dict[str, str] = {}

    def index_repository(
        self,
        repo_root: Path,
        ignore_dirs: set[str] | None = None,
        use_cache: bool = True,
    ) -> None:
        ignored = ignore_dirs or _DEFAULT_IGNORED_DIRS
        cache_path = repo_root / ".pr-sqa" / "cache" / "callgraph_v1.json"
        old_cache = self._load_cache(cache_path) if use_cache else {}
        new_cache: dict[str, dict] = {}

        supported_exts = {".py", ".ts", ".tsx", ".js", ".jsx", ".go"}
        for file_path in sorted(repo_root.rglob("*")):
            if not file_path.is_file() or file_path.suffix not in supported_exts:
                continue
            if any(part in ignored for part in file_path.parts):
                continue

            rel_path = file_path.relative_to(repo_root).as_posix()
            try:
                stat = file_path.stat()
            except OSError:
                continue
            sig_key = f"{stat.st_mtime_ns}:{stat.st_size}"

            cached_entry = old_cache.get(rel_path)
            if cached_entry and cached_entry.get("sig") == sig_key:
                entry = cached_entry
            else:
                try:
                    source = file_path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                entry = self._extract_file_entry(file_path.suffix, rel_path, source, sig_key)

            if entry is not None:
                new_cache[rel_path] = entry
                self._ingest_entry(rel_path, entry)

        if use_cache and (repo_root / ".git").exists():
            self._save_cache(cache_path, new_cache)

    def _extract_file_entry(
        self, suffix: str, rel_path: str, source: str, sig_key: str
    ) -> dict | None:
        if suffix == ".py":
            try:
                tree = ast.parse(source, filename=rel_path)
            except SyntaxError:
                return None
            visitor = _PythonSymbolVisitor(rel_path)
            visitor.visit(tree)
            return {
                "sig": sig_key,
                "calls": {k: sorted(v) for k, v in visitor.calls.items()},
                "signatures": visitor.signatures,
            }

        # Lightweight deterministic extraction for JS/TS and Go
        calls: dict[str, list[str]] = {}
        signatures: dict[str, str] = {}
        pattern = _GO_FUNC_RE if suffix == ".go" else _JS_FUNC_RE
        matches = list(pattern.finditer(source))

        for idx, match in enumerate(matches):
            groups = [g for g in match.groups() if g is not None]
            name = groups[0] if groups else "fn"
            params = groups[1] if len(groups) > 1 else ""
            fq = f"{rel_path}::{name}"
            signatures[fq] = f"{name}({params.strip()})"

            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(source)
            body = source[start:end]
            found_calls = {
                c for c in _GENERIC_CALL_RE.findall(body) if c not in _JS_GO_SKIP_KEYWORDS and c != name
            }
            calls[fq] = sorted(found_calls)

        if not calls:
            mod_fq = f"{rel_path}::<module>"
            calls[mod_fq] = sorted(
                {c for c in _GENERIC_CALL_RE.findall(source) if c not in _JS_GO_SKIP_KEYWORDS}
            )
            signatures[mod_fq] = rel_path

        return {"sig": sig_key, "calls": calls, "signatures": signatures}

    def _ingest_entry(self, rel_path: str, entry: dict) -> None:
        for fq_name, called_names in entry.get("calls", {}).items():
            self.symbol_files[fq_name] = rel_path
            for target in called_names:
                self.callees[fq_name].add(target)
                self.callers[target].add(fq_name)
        for fq_name, signature in entry.get("signatures", {}).items():
            self.symbol_signatures[fq_name] = signature

    def analyze_impact(self, changed_files: list[str], max_depth: int = 3) -> CallGraphImpact:
        """Traverse callers and callees from all symbols defined in changed_files."""
        changed_set = set(changed_files)
        seed_symbols = [
            sym for sym, path in self.symbol_files.items() if path in changed_set
        ]

        downstream = self._bfs(seed_symbols, self.callers, max_depth)
        upstream = self._bfs(seed_symbols, self.callees, max_depth)

        impacted_files: set[str] = set(changed_files)
        impacted_signatures: dict[str, str] = {}

        for sym in seed_symbols:
            if sym in self.symbol_signatures:
                impacted_signatures[sym] = self.symbol_signatures[sym]

        for neighbors in list(downstream.values()) + list(upstream.values()):
            for sym in neighbors:
                if sym in self.symbol_files:
                    impacted_files.add(self.symbol_files[sym])
                if sym in self.symbol_signatures:
                    impacted_signatures[sym] = self.symbol_signatures[sym]

        return CallGraphImpact(
            seed_symbols=sorted(seed_symbols),
            downstream_callers={k: sorted(v) for k, v in downstream.items()},
            upstream_callees={k: sorted(v) for k, v in upstream.items()},
            impacted_files=sorted(impacted_files),
            impacted_signatures=dict(sorted(impacted_signatures.items())[:40]),
        )

    @staticmethod
    def _bfs(
        seeds: list[str],
        adjacency: dict[str, set[str]],
        max_depth: int,
    ) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for seed in seeds:
            visited: set[str] = set()
            short_name = seed.split("::")[-1].split(".")[-1]
            queued: set[str] = {seed, short_name}
            queue: deque[tuple[str, int]] = deque([(seed, 0), (short_name, 0)])
            while queue:
                node, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for neighbor in adjacency.get(node, ()):
                    if neighbor != seed:
                        visited.add(neighbor)
                    if neighbor not in queued:
                        queued.add(neighbor)
                        queue.append((neighbor, depth + 1))
                    short_neighbor = neighbor.split("::")[-1].split(".")[-1]
                    if short_neighbor not in queued:
                        queued.add(short_neighbor)
                        queue.append((short_neighbor, depth + 1))
            if visited:
                result[seed] = visited
        return result

    @staticmethod
    def _load_cache(cache_path: Path) -> dict[str, dict]:
        if not cache_path.exists():
            return {}
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _save_cache(cache_path: Path, data: dict[str, dict]) -> None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            pass


class _PythonSymbolVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self.scope_stack: list[str] = []
        self.calls: dict[str, set[str]] = defaultdict(set)
        self.signatures: dict[str, str] = {}

    def _current_fq(self) -> str:
        scope = ".".join(self.scope_stack) if self.scope_stack else "<module>"
        return f"{self.rel_path}::{scope}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scope_stack.append(node.name)
        fq = self._current_fq()
        self.calls.setdefault(fq, set())
        self.signatures[fq] = f"class {node.name}"
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_fn(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_fn(node, is_async=True)

    def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool) -> None:
        self.scope_stack.append(node.name)
        fq = self._current_fq()
        self.calls.setdefault(fq, set())
        args = [a.arg for a in node.args.args]
        prefix = "async def" if is_async else "def"
        self.signatures[fq] = f"{prefix} {node.name}({', '.join(args)})"
        self.generic_visit(node)
        self.scope_stack.pop()

    def visit_Import(self, node: ast.Import) -> None:
        fq = self._current_fq()
        for alias in node.names:
            self.calls[fq].add(alias.name.split(".")[-1])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        fq = self._current_fq()
        for alias in node.names:
            if alias.name != "*":
                self.calls[fq].add(alias.name)

    def visit_Call(self, node: ast.Call) -> None:
        callee = _extract_call_name(node.func)
        if callee:
            self.calls[self._current_fq()].add(callee)
        self.generic_visit(node)


def _extract_call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None
